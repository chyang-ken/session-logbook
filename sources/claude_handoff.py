"""Read the last Claude compaction on the already selected conversation."""
from sources import anchored_transcript, claude_history, claude_messages
from sources.agent_handoff import Item, result_text


def _preserved(rows, segment, summary_id):
    """Verify the client's retained chain. A physical interval could include a fork."""
    if not segment:
        return set()
    if not isinstance(segment, dict) or segment.get('anchorUuid') != summary_id:
        return None
    by_id = {}
    for row in rows:
        uid = row['uuid']
        if uid:
            by_id[uid] = row if uid not in by_id else None
    uid, head = segment.get('tailUuid'), segment.get('headUuid')
    found = set()
    while isinstance(uid, str) and uid not in found and by_id.get(uid):
        found.add(uid)
        if uid == head:
            return found
        uid = by_id[uid]['parent']
    return None


def _items(path, entry, earlier=False, preserved=False):
    def item(kind, text, tool=None):
        tool = tool or {}
        index = tool.get('content_index')
        selector = f'message.content.{index}' if index is not None else ''
        return Item(path, entry['line'], kind, text, selector, earlier, tool.get('id') or '', preserved)

    kind = entry['kind']
    if kind == 'compact_summary':
        yield item('summary', entry['text'])
    elif entry['is_meta'] or entry.get('suppressed'):
        return
    elif kind == 'user_record':
        for result in entry['results']:
            receipt = result['receipt']
            text = '\n'.join(result_text(part['text']) for part in receipt['parts'])
            yield item('error' if receipt['is_error'] else 'result', text, receipt)
        body = entry['body']
        if body and body['kind'] == 'user':
            yield item('user', body['inline_text'])
        elif body and body['kind'] == 'event':
            yield item('event', body['event']['text'])
    elif kind == 'assistant':
        for block in entry['blocks']:
            if block['kind'] == 'text':
                yield item('assistant', block['text'])
            elif block['kind'] == 'tool':
                message = block['message']
                if message:
                    yield item('assistant', message['kind'] + ': ' + message['text'], block)
                else:
                    target = anchored_transcript._tool_input_summary(block['name'], block['input'])
                    yield item('call', f"{block['name']}: {target}", block)
    elif kind == 'relay':
        yield item('event', 'Teammate: ' + entry['event']['text'])
    elif kind in ('queued_input', 'notification', 'api_error'):
        prefix = '' if entry.get('delivered') or kind == 'api_error' else ' (delivery unconfirmed)'
        yield item('error' if kind == 'api_error' else 'event', kind + prefix + ': ' + entry['text'])


def collect(paths, window=None):
    """Keep prior human turns with their last replies, then the native resume state.

    Use indexed coordinates to skip old receipts without decoding their payloads.
    Window membership and in-file branch selection stay with the ordinary readers.
    """
    if window and (window.issues or any(s['parallel'] or not s['proven'] for s in window.seams)):
        return None
    parts, boundary = [], None
    for k, path in enumerate(paths):
        value, rows = claude_history.selected_rows(path)
        if window:
            rows = [row for row in rows if window.role(k, row['line']) == 'own']
        rows = [r for r in rows if not r['sidechain']]
        parts.append((str(path), value, rows))
        selected = {row['line'] for row in rows}
        for marker in value['compactions']:
            if marker['line'] in selected:
                boundary = k, marker
    if not boundary:
        return None
    part, marker = boundary
    line = marker['line']
    before, preserved, after = [], [], []
    for k, (path, value, rows) in enumerate(parts):
        def parse(selection):
            feed = claude_history.read_rows(path, selection, value)
            return claude_messages.parse(feed)['records']

        recent = [r for r in rows if (k, r['line']) >= (part, line)]
        entries = parse(recent) if recent else []
        kept = set()
        if k == part:
            summaries = [e for e in entries if e['kind'] == 'compact_summary']
            if len(summaries) != 1:
                return None
            summary_line = summaries[0]['line']
            summary_id = next(r['uuid'] for r in recent if r['line'] == summary_line)
            kept = _preserved(rows, marker['preserved_segment'], summary_id)
            if kept is None or (marker['preserved_messages'] and not kept):
                return None
            segment = [r for r in rows if r['uuid'] in kept and r['line'] < line]
            if len(segment) != len(kept):
                return None
            for entry in parse(segment) if segment else ():
                if entry['kind'] != 'compact_summary':
                    preserved.extend(_items(path, entry, preserved=True))
        for entry in entries:
            after.extend(_items(path, entry))
        if k <= part:
            # A tool-only row or empty message must not replace the last actual
            # reply that gives meaning to a short confirmation.
            early = [r for r in rows if (k, r['line']) < (part, line) and r['uuid'] not in kept
                     and (r['user_turn'] or r['type'] == 'assistant')]
            for entry in parse(early):
                for it in _items(path, entry, earlier=True):
                    if it.kind == 'assistant' and before and before[-1].kind == 'assistant':
                        before[-1] = it
                    elif it.kind in ('user', 'assistant'):
                        before.append(it)
    pivot = Item(str(paths[part]), line, 'boundary', 'Claude compaction')
    summary = [it for it in after if it.kind == 'summary']
    if len(summary) != 1:
        return None
    note = ('Claude client summary, retained chain and later records. '
            'Earlier user turns and last replies are historical. Branch selection unverified.')
    return before + [pivot] + summary + preserved + [it for it in after if it.kind != 'summary'], note
