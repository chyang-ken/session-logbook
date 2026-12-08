"""Fit a rendered anchored transcript into a reader's budget for a handoff (pure, no model).

A handoff is how one agent's session reaches a reader that cannot use this repository's
Skill: a web or phone chat, a local tool without the Skill, or a person. The anchored
transcript already drops most bulk, but a long session still renders to megabytes, and a
reader that cannot hold all of it truncates silently -- usually the end, which is where the
current state is. This module shortens the transcript deterministically instead, and says
exactly what it shortened:

- the most recent turns stay verbatim, because they carry the live request, the latest
  corrections and the current state;
- every earlier turn keeps what the user said (long pastes are cut, the cut is marked) and
  only the last assistant message of that turn, which is usually its conclusion; tool
  actions, thinking and intermediate messages of those turns are left out;
- if even that does not fit, the oldest turns are dropped whole and named.

Every kept item keeps its `[L#]` / `[N#]` anchor, so a reader that can open the source file
recovers anything cut. The output never pretends to be the full record: a header says what
was kept, what was compacted and what was dropped, and reminds the reader that USER lines are
the user's own words while ASSISTANT lines are the previous agent's statements, not decisions.

No model is called. Summarizing is the reading agent's job (see docs/philosophy.md); this
only decides what text reaches it. See docs/decisions/2026-11-30-handoff-version.md.
"""
from __future__ import annotations

import re

from sources.anchored_transcript import USER_TURN_RE

# Default reader budget in characters. Picked conservatively for pasting into a web chat;
# a local tool can be given more. Measured sizes are in the decision record.
DEFAULT_BUDGET = 100_000
# Share of the budget the verbatim recent turns may take before older turns are compacted.
RECENT_SHARE = 0.6
# Per-item caps for compacted earlier turns: first pass, then a tighter second pass.
EARLY_CAPS = ((2_000, 1_500), (1_000, 800), (600, 500), (400, 400), (200, 200))
# Cap for any single item when even the last turn alone does not fit.
LAST_TURN_ITEM_CAP = 4_000

# Where an item starts: an anchored line (`[L12] ...`, Devin's `## [N7] ...`, or a
# conversation window's `[F3:L12] ...`, which names its own file).
_ITEM_RE = re.compile(r"^(?:##\s*)?\[(?:F\d+:)?[LN]\d+\]")
_ASSISTANT_RE = re.compile(r"^(?:##\s*)?\[[LN]\d+\]\s+ASSISTANT\b")
_ANCHOR_RE = re.compile(r"\[([LN])(\d+)\]")


def _cut(text: str, limit: int) -> str:
    """Cut to `limit` chars with the same marker the anchored renderer uses."""
    return text if len(text) <= limit else text[:limit] + f" …[+{len(text) - limit} chars truncated]"


class _Turn:
    __slots__ = ("number", "banner", "user_text", "items")

    def __init__(self, number, banner):
        self.number = number
        self.banner = banner
        self.user_text = []   # lines of the user's message, before the first item
        self.items = []       # each item is a list of lines

    def verbatim(self) -> str:
        lines = [self.banner, *self.user_text]
        for item in self.items:
            lines.extend(item)
        return "\n".join(lines)

    def compacted(self, user_cap: int, assistant_cap: int, anchored: bool = True) -> str:
        lines = [self.banner]
        user = "\n".join(self.user_text).strip("\n")
        if user:
            lines.append(_cut(user, user_cap))
        replies = [item for item in self.items if _ASSISTANT_RE.match(item[0])]
        if replies:
            lines.append(_cut("\n".join(replies[-1]), assistant_cap))
        left_out = [item for item in self.items if not replies or item is not replies[-1]]
        if left_out:
            anchors = [(kind, int(n)) for item in left_out for kind, n in _ANCHOR_RE.findall(item[0])[:1]]
            span = ""
            if anchors and anchored:
                kind = anchors[0][0]
                numbers = [n for k, n in anchors if k == kind]
                span = f" ({kind}{min(numbers)}-{kind}{max(numbers)})"
            lines.append(f"  … {len(left_out)} earlier item(s) of this turn left out{span}")
        return "\n".join(lines)

    def tail_fit(self, limit: int, anchored: bool = True):
        """This turn within `limit` chars: the user's words, then the newest items that fit.

        Items are cut at LAST_TURN_ITEM_CAP; older items that do not fit are left out and
        named. Returns `(text, cut_items, left_out)`.
        """
        user = _cut("\n".join(self.user_text).strip("\n"), min(LAST_TURN_ITEM_CAP, max(limit // 4, 200)))
        size = len(self.banner) + len(user) + 2 + 120   # the left-out line
        kept, cut_items = [], 0
        for item in reversed(self.items):
            text = "\n".join(item)
            if len(text) > LAST_TURN_ITEM_CAP:
                text, cut_items = _cut(text, LAST_TURN_ITEM_CAP), cut_items + 1
            if size + len(text) + 1 > limit:
                break
            kept.insert(0, text)
            size += len(text) + 1
        left_out = self.items[: len(self.items) - len(kept)]
        lines = [self.banner, user]
        if left_out:
            anchors = [int(n) for item in left_out for _, n in _ANCHOR_RE.findall(item[0])[:1]]
            span = f" (L{min(anchors)}-L{max(anchors)})" if anchors and anchored else ""
            lines.append(f"  … {len(left_out)} earlier item(s) of this turn left out to fit{span}")
        lines.extend(kept)
        return "\n".join(lines), cut_items, len(left_out)


def _split(body: str):
    """(prefix lines before the first turn, [turns])."""
    prefix, turns = [], []
    for line in body.splitlines():
        match = USER_TURN_RE.match(line)
        if match:
            turns.append(_Turn(int(match.group(1)), line))
        elif not turns:
            prefix.append(line)
        elif _ITEM_RE.match(line):
            turns[-1].items.append([line])
        elif turns[-1].items:
            turns[-1].items[-1].append(line)
        else:
            turns[-1].user_text.append(line)
    return prefix, turns


def _turn_range(turns) -> str:
    """`U1, U930-U1009`: contiguous runs of the given turns, or `none`."""
    runs, numbers = [], [t.number for t in turns]
    for number in numbers:
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return ", ".join(f"U{a}" if a == b else f"U{a}-U{b}" for a, b in runs) or "none"


def fit(text: str, budget: int = DEFAULT_BUDGET, anchored: bool = True):
    """Return `(text, info)` with `text` at or under `budget` chars when that is achievable.

    `anchored=False` is for a reader that will get the text with its source anchors stripped
    (see `strip_anchors`): the notes then do not promise recovery from a source it cannot open.

    `info` describes what happened, for headers and UI: `mode` is `full` (nothing changed),
    `compacted`, or `truncated` (no `[U#]` turn to work with, so the start was cut), plus
    character counts and turn ranges. A transcript that already fits is returned unchanged.
    """
    if budget < 1_000:
        raise ValueError("budget must be at least 1000 characters")
    info = {"mode": "full", "budget": budget, "full_chars": len(text)}
    if len(text) <= budget:
        info["chars"] = len(text)
        return text, info

    prefix, turns = _split(text)
    if not turns:
        kept = text[-(budget - 200):]
        cut = len(text) - len(kept)
        out = (f"# HANDOFF: truncated; this transcript has no [U#] turn to compact by, so the "
               f"first {cut} characters were cut.\n" + kept)
        info.update(mode="truncated", chars=len(out), cut_chars=cut)
        return out, info

    head = "\n".join(prefix).rstrip("\n")
    if len(head) > budget // 5:
        # Whatever precedes the first turn (a CLI header, injected context) is not allowed to
        # crowd out the conversation.
        head = _cut(head, budget // 5)
    room = budget - len(head) - 1_200   # header notes and section rulers

    # Recent turns, newest first, verbatim while they fit their share.
    recent, used = [], 0
    for turn in reversed(turns):
        size = len(turn.verbatim()) + 1
        if recent and used + size > room * RECENT_SHARE:
            break
        recent.insert(0, turn)
        used += size
    recent_text = "\n".join(t.verbatim() for t in recent)
    last_note = ""
    recent_limit = int(room * RECENT_SHARE) if len(turns) > 1 else room
    if len(recent_text) > recent_limit:
        # Only the newest turn was taken and it alone is over its share.
        recent_text, cut_items, left_out = recent[0].tail_fit(recent_limit, anchored)
        parts_ = []
        if left_out:
            parts_.append(f"its {left_out} oldest item(s) were left out")
        if cut_items:
            parts_.append(f"{cut_items} item(s) over {LAST_TURN_ITEM_CAP} characters were cut")
        if len("\n".join(recent[0].user_text)) > LAST_TURN_ITEM_CAP:
            parts_.append("the user's message was cut")
        last_note = "; in the newest turn " + " and ".join(parts_) if parts_ else ""

    early = turns[: len(turns) - len(recent)]
    early_room = room - len(recent_text)
    caps_used = None
    early_text, dropped = "", []
    for caps in EARLY_CAPS:
        early_text = "\n".join(t.compacted(*caps, anchored) for t in early)
        caps_used = caps
        if len(early_text) <= early_room:
            break
    if len(early_text) > early_room:
        # Drop the oldest compacted turns until the rest fits, but keep the first turn: it
        # usually states the task, which nothing later repeats.
        pieces = [t.compacted(*caps_used, anchored) for t in early]
        keep_first = 1 if len(pieces) > 1 else 0
        size = sum(len(piece) + 1 for piece in pieces)
        cut = keep_first
        while cut < len(pieces) and size > early_room:
            size -= len(pieces[cut]) + 1
            cut += 1
        dropped = early[keep_first:cut]
        early = early[:keep_first] + early[cut:]
        early_text = "\n".join(pieces[:keep_first] + pieces[cut:])
        if size > early_room:
            # Even the first turn alone is over the room left; cut it to what is left.
            early_text = _cut(early_text, max(early_room - 40, 0))

    notes = [
        f"# HANDOFF: compacted to fit {budget} characters (the full transcript is {len(text)}).",
        f"# HANDOFF_RECENT: {_turn_range(recent)} verbatim{last_note}.",
    ]
    if early:
        notes.append(
            f"# HANDOFF_EARLIER: {_turn_range(early)} compacted: what the user said is kept "
            f"(cut after {caps_used[0]} characters), plus only the last assistant message of each "
            f"turn (cut after {caps_used[1]}); tool actions, thinking and other messages are left out.")
    if dropped:
        notes.append(f"# HANDOFF_DROPPED: {_turn_range(dropped)} left out entirely to fit"
                     + (f" (U{early[0].number}, which usually states the task, is kept)."
                        if early and early[0].number < dropped[0].number else "."))
    notes.append("# USER lines are the user's own words (requests, decisions); ASSISTANT lines are "
                 "the previous agent's statements, which the user may not have accepted.")
    notes.append("# Anything cut can be recovered from the source at the cited [L#]/[N#] anchor."
                 if anchored else
                 "# This copy carries no source references; ask the user if a cut detail matters.")

    parts = [head, *notes, ""]
    if early:
        parts += ["━━━━━━━━━━ EARLIER TURNS (compacted) ━━━━━━━━━━", early_text, ""]
    parts += ["━━━━━━━━━━ RECENT TURNS (verbatim) ━━━━━━━━━━", recent_text]
    out = "\n".join(part for part in parts if part is not None).lstrip("\n")
    if len(out) > budget:
        # The estimates above left too little slack (very long notes, many short lines).
        # Give up text from the oldest part of the conversation, never the newest.
        over = len(out) - budget + 60
        marker = "…[earlier text cut to fit]\n"
        if early and len(early_text) > over:
            early_text = marker + early_text[over:]
            parts[parts.index("━━━━━━━━━━ EARLIER TURNS (compacted) ━━━━━━━━━━") + 1] = early_text
        else:
            recent_text = marker + recent_text[over + len(early_text):]
            parts = [p for p in parts if p not in ("━━━━━━━━━━ EARLIER TURNS (compacted) ━━━━━━━━━━", early_text)]
            parts[-1] = recent_text
        out = "\n".join(part for part in parts if part is not None).lstrip("\n")
    info.update(mode="compacted", chars=len(out), turns=len(turns),
                recent=_turn_range(recent), earlier=_turn_range(early),
                dropped=_turn_range(dropped) if dropped else None)
    return out, info


def strip_anchors(text: str) -> str:
    """Remove `[L#]` / `[N#]` source anchors for a reader that cannot open the source file.

    `[U#]` turn numbers stay: they still let that reader and the user refer to a turn.
    """
    return re.sub(r"\[(?:F\d+:)?[LN]\d+\] ?", "", text)
