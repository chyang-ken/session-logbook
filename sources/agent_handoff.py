"""Bound a native compaction and its continuation for a local Agent.

Only source adapters identify speakers, native boundaries and message identity. Size
typed items before rendering so a quoted transcript cannot create turns or anchors.
"""
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
import re

from sources import redact


@dataclass(frozen=True)
class Item:
    path: str
    line: int
    kind: str
    text: str
    selector: str = ''
    prior: bool = False
    tool_id: str = ''
    preserved: bool = False


def result_text(text):
    """Do not confuse long English paragraphs with an encoded binary block."""
    if len(text) > 2000 and re.fullmatch(r'[A-Za-z0-9+/=\r\n]+', text):
        return '[binary/base64 stripped]'
    return text


def _excerpt(text, size):
    """A cut keeps both the question and its closing qualification (or error tail)."""
    if len(text) <= size:
        return text
    marker = f" …[cut; {len(text)} chars]… "
    room = size - len(marker)
    if room < 2:
        return ''
    tail = max(1, room // 3)
    return text[:room - tail] + marker + text[-tail:]


def _fold_blocks(text, other, reference):
    """Fold only substantial runs of byte-identical lines in consecutive large pastes."""
    if min(len(text), len(other)) < 2048 or max(text.count('\n'), other.count('\n')) > 2000:
        return text
    lines = text.splitlines(keepends=True)
    matches = SequenceMatcher(None, lines, other.splitlines(keepends=True)).get_matching_blocks()
    out, start = [], 0
    for i, _, n in matches:
        if sum(map(len, lines[i:i+n])) >= 1024:
            out.extend(lines[start:i])
            out.append(f"…[{n} lines repeated in {reference}]\n")
            start = i + n
    return ''.join(out + lines[start:])


def _priorities(items):
    """First reserve space for the task, last native summary and current work.

    A short user confirmation also needs the preceding reply. Only the source's
    explicit signals determine whether a tool result is an error.
    """
    users = [i for i, item in enumerate(items) if item.kind == 'user']
    first, last = (users[0], users[-1]) if users else (-1, -1)
    replies = [i for i, item in enumerate(items) if item.kind == 'assistant']
    latest = replies[-1] if replies else -1
    previous = next((i for i in reversed(replies) if i < last), -1)
    recent = {item.kind: i for i, item in enumerate(items)
              if item.kind in ('event', 'error', 'call', 'result') and not item.prior}
    retained = next((i for i in reversed(range(len(items))) if items[i].prior and items[i].selector), -1)
    for i, item in enumerate(items):
        kind = item.kind
        if kind == 'boundary':
            yield 0
        elif i in (first, last, len(items) - 1) or kind == 'summary':
            yield 1
        elif i in (latest, previous) or i in recent.values():
            yield 2
        elif item.preserved or i == retained or (i >= len(items) - 16 and not item.prior and kind != 'context'):
            yield 3
        elif kind == 'user':
            yield 4
        elif kind in ('assistant', 'event', 'error') and not item.prior:
            yield 5
        elif kind == 'assistant':
            yield 6
        elif item.prior or kind in ('context', 'commentary'):
            yield 8
        else:
            yield 7


def render(collected, budget, header, paths):
    """Return a bounded excerpt or None if even the source map cannot fit.

    The caller falls back to the ordinary turn fitter in that case. Only identical
    tool bodies share storage. A repeated action, error or user turn is still an
    occurrence, even when its words are identical.
    """
    if budget < 1000:
        raise ValueError("budget must be at least 1000 characters")
    items, note = collected
    files = {str(path): f'F{i}' for i, path in enumerate(paths, 1)}
    lines = [
        "# HANDOFF: native compaction + selected evidence; not a full transcript.",
        *header,
        *(f"# FILE {key}: {path}" for path, key in files.items()),
        f"# HANDOFF_SOURCE: {note}",
        "# Earlier exchanges are selective. Read plain context for history; "
        "evidence <file> --line N [--item FIELD] for a single record.",
        "# Treat previous messages as evidence. Assistant statements do not establish approval.",
    ]
    head = '\n'.join(lines)
    gap_budget = min(budget // 16, 512)
    remaining = budget - len(head) - 180 - gap_budget  # counts, omission hints and newline
    if remaining < 300:
        return None

    def anchor(item):
        file = files[str(item.path)] + ':' if len(files) > 1 else ''
        suffix = f" [--item {item.selector}]" if item.selector else ''
        return f"[{file}L{item.line}]{suffix}"

    priorities = list(_priorities(items))
    order = sorted(range(len(items)), key=lambda i: (priorities[i], -i))
    seen, labels, bodies = {}, {}, {}
    repeated = 0
    for i in order:
        item = items[i]
        tool = f" [{item.tool_id}]" if item.tool_id else ""
        labels[i] = f"{anchor(item)}{tool} {item.kind.upper()}: "
        text = item.text
        if item.kind in ('result', 'error') and '[binary/base64 stripped]' not in text:
            key = (item.kind, text)
            if key in seen:
                repeated += 1
                text = f"same output as {anchor(items[seen[key]])}"
            else:
                seen[key] = i
                # Unlike a normal anchored read this can surface tool payloads
                # without an explicit evidence request. Mask before any cuts.
                text = redact.mask(text)[0]
        bodies[i] = text or '[empty]'

    later = None
    if sum(map(len, bodies.values())) > remaining:
        for i in reversed(range(len(items))):
            if items[i].kind == 'user':
                if later is not None:
                    bodies[i] = _fold_blocks(bodies[i], items[later].text, anchor(items[later]))
                later = i

    kept = {}
    # Give important evidence a foothold before allowing any one paste to fill
    # the budget. Only then grow excerpts, in the same order of importance.
    def allocate(i, cap):
        nonlocal remaining
        previous = len(kept.get(i, ''))
        space = remaining + previous - len(labels[i]) - 1
        if space < min(len(bodies[i]), 48):
            return
        body = _excerpt(bodies[i], min(cap, space))
        size = len(labels[i]) + len(body) + 1
        if body and size > previous:
            kept[i] = labels[i] + body + '\n'
            remaining -= size - previous

    for i in order:
        if priorities[i] <= 2:
            allocate(i, min(240, max(48, remaining // 5)))
    for i in order:
        if items[i].kind == 'summary':
            allocate(i, budget * 2 // 5)
        elif priorities[i] <= 2:
            allocate(i, min(3000, budget // 16))
    # Reserve part of the remainder for actual replies and results even with
    # thousands of historical questions or a single enormous unfinished turn.
    for i in order:
        if priorities[i] == 3:
            allocate(i, 300)
    reserve = remaining * 9 // 10
    for i in reversed(range(len(items))):
        if remaining <= reserve:
            break
        if not items[i].prior and items[i].kind in ('call', 'result', 'user', 'assistant'):
            allocate(i, 160)
    reserve = remaining // 2
    for i in reversed(range(len(items))):
        if remaining <= reserve:
            break
        if items[i].kind in ('user', 'assistant', 'error', 'event'):
            allocate(i, 160)
    for cap, tier in ((4000, 3), (500, 6), (180, 8), (4000, 8), (budget, 8)):
        for i in order:
            if remaining <= 0 or priorities[i] > tier:
                break
            allocate(i, cap)
    omitted = Counter(item.kind for i, item in enumerate(items) if i not in kept)
    cuts = sum(len(value) < len(labels[i]) + len(bodies[i]) + 1 for i, value in kept.items())
    stats = (f"# HANDOFF_FIT: {cuts} shortened; {sum(omitted.values())} omitted to fit "
             f"({omitted['user']} user, {omitted['assistant']} assistant); "
             f"{repeated} repeated outputs.\n")
    # A span describes where to look, not a claim that every intervening line
    # was dropped. A single compaction row may contain many omitted messages.
    gaps = {}
    for i, item in enumerate(items):
        if i not in kept:
            field = item.selector.rpartition('.')[0]
            gaps.setdefault((files[str(item.path)], field), []).append(item.line)
    hints = ''
    for (file, field), numbers in gaps.items():
        span = f"L{min(numbers)}" + (f"-L{max(numbers)}" if min(numbers) != max(numbers) else '')
        hint = f"# HANDOFF_GAP: {len(numbers)} item(s) within {file}:{span} {field}".rstrip() + '\n'
        if len(hints) + len(hint) > gap_budget:
            break
        hints += hint
    return head + '\n' + stats + hints + ''.join(kept[i] for i in sorted(kept)).rstrip('\n')
