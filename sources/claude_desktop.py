"""Conservative, read-only relationships from Claude Desktop rewind descriptors.

Copied transcript content and priorCliSessionIds are deliberately insufficient.
Only explicit rewind edges ending at the descriptor's current CLI session count.
"""
import fnmatch
import json
import os
from pathlib import Path
import threading
import time

DESKTOP_ROOT = Path.home() / 'Library/Application Support/Claude/claude-code-sessions'

# The descriptor keys this module reads. A descriptor file carries much more (on one machine
# 1,003 files held 80 MB of JSON), and every list refresh and every opened Session used to
# parse all of it twice. Parsed files are kept per root and reused while their stat
# signature holds; only these keys are retained.
DESCRIPTOR_KEYS = ('sessionId', 'cliSessionId', 'cwd', 'rewindEdges', 'priorCliSessionIds',
                   'spawnedFrom', 'forkedFromSessionId', 'title')
# A file modified this recently is read again on every call, and its content rather than its
# stat signature identifies it: two writes inside one filesystem timestamp tick can leave the
# size and the modification time unchanged (the "racily clean" case git guards against).
RACY_SECONDS = 2.0
_descriptor_files = {}  # str(root) -> {str(path): (stat signature, kept descriptor)}
_descriptor_lock = threading.Lock()
_DESCRIPTOR_ROOTS_KEPT = 8
_resolved = {}  # path string -> (resolved string, monotonic time it was resolved)
RESOLVE_TTL = 60.0
stats = {'descriptor_reads': 0, 'descriptor_reuses': 0}


def _read_descriptor(path):
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    return {key: value[key] for key in DESCRIPTOR_KEYS if key in value}


def descriptor_snapshot(root=None):
    """`(signature, descriptors)` for every readable descriptor under `root`, in path order.

    `signature` changes whenever any descriptor may have: a file is added, removed or
    rewritten, or was modified too recently for its stat signature to be trusted. Callers may
    memoize anything derived from the descriptors on it. The descriptors are shared between
    calls: read them, never change them.
    """
    root = DESKTOP_ROOT if root is None else root
    key = str(root)
    with _descriptor_lock:
        known = _descriptor_files.get(key, {})
    kept, signature, result = {}, [], []
    now = time.time()
    for name in _descriptor_paths(key):
        try:
            st = os.stat(name)
        except OSError:
            continue
        stamp = (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        cached = known.get(name)
        if cached is not None and cached[0] == stamp:
            value = cached[1]
            stats['descriptor_reuses'] += 1
        else:
            value = _read_descriptor(Path(name))
            stats['descriptor_reads'] += 1
        racy = now - max(st.st_mtime_ns, st.st_ctime_ns) / 1e9 < RACY_SECONDS
        if value is None:
            signature.append((name, stamp, None))
            continue
        if racy:
            signature.append((name, stamp, json.dumps(value, sort_keys=True)))
        else:
            signature.append((name, stamp))
            kept[name] = (stamp, value)
        result.append(value)
    with _descriptor_lock:
        _descriptor_files.pop(key, None)
        _descriptor_files[key] = kept
        while len(_descriptor_files) > _DESCRIPTOR_ROOTS_KEPT:
            _descriptor_files.pop(next(iter(_descriptor_files)))
    return tuple(signature), result


def _descriptor_paths(root):
    """What `sorted(Path(root).glob('*/*/local_*.json'))` names, as strings, in the same order.

    Hand-rolled because this runs on every list refresh and every opened Session, and
    pathlib's glob and Path ordering cost far more than the two directory levels they walk.
    """
    def entries(directory, keep):
        try:
            with os.scandir(directory) as found:
                return [entry.path for entry in found if keep(entry)]
        except OSError:
            return []

    def is_dir(entry):
        try:
            return entry.is_dir()
        except OSError:
            return False

    found = []
    for account in entries(root, is_dir):
        for folder in entries(account, is_dir):
            found.extend(entries(folder, lambda e: fnmatch.fnmatchcase(e.name, 'local_*.json')))
    # Path ordering compares path components, which is not plain string order ('-' < '/').
    return sorted(found, key=lambda name: name.split(os.sep))


def _descriptors(root):
    return descriptor_snapshot(root)[1]


def _project(value):
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        return None
    # Resolving touches the filesystem once per path component, and the same few hundred
    # directories are asked about thousands of times per list refresh. A symlink that moves
    # is picked up within RESOLVE_TTL.
    now = time.monotonic()
    cached = _resolved.get(value)
    if cached is not None and now - cached[1] < RESOLVE_TTL:
        return cached[0]
    resolved = str(Path(value).resolve())
    if len(_resolved) > 65536:
        _resolved.clear()
    _resolved[value] = (resolved, now)
    return resolved


def _identity(value):
    return isinstance(value, str) and bool(value)


def _in_project(value, project):
    """A display directory can move below the Desktop's stable working root."""
    value = _project(value)
    if value is None:
        return False
    try:
        Path(value).relative_to(project)
        return True
    except ValueError:
        return False


def annotate_sessions(items, descriptor_root=None, in_place=False):
    """Return copied cards with verified rewind metadata; never remove cards.

    Current cards receive ``rewind_history`` (newest ancestor first). Older
    cards receive ``rewind_current_session_id``. Every annotated card receives
    ``desktop_session_id``. Consumers decide whether to collapse older cards.
    Ambiguous, unavailable, or inconsistent evidence leaves cards unchanged.
    ``in_place`` annotates the given cards instead, for a caller that already owns copies.
    """
    result = list(items) if in_place else [dict(item) for item in items]
    # Repeated enrichment cannot retain a relationship after its evidence changes.
    for item in result:
        for key in ('rewind_history', 'rewind_current_session_id', 'desktop_session_id'):
            item.pop(key, None)
    chains, by_id = _rewind_chains(result, descriptor_root)
    for desktop, current, chain, edges in chains:
        for sid in chain[1:]:
            by_id[sid][0].update(desktop_session_id=desktop, rewind_current_session_id=current)
        by_id[current][0].update(desktop_session_id=desktop,
                                 rewind_history=_rewind_history(chain, edges, by_id))
    return result


def _rewind_history(chain, edges, by_id):
    history = []
    for sid, edge in zip(chain[1:], edges):
        item = by_id[sid][0]
        history.append({'session_id': sid,
                        'title': item.get('display_title') or item.get('title_override')
                        or item.get('custom_title') or sid,
                        'rewound_at': edge.get('at'), 'fork_point': edge['forkPoint']})
    return history


def _rewind_chains(items, descriptor_root=None):
    """`(chains, by_id)`: the verified rewind chains and the Claude cards by id.

    A chain is `(desktop id, current record id, [current, parent, ...], [edge, ...])`. No two
    chains share a record. `items` is only read, so a caller that needs one record's fields
    does not have to copy every card first.
    """
    by_id = {}
    for item in items:
        if item.get('source', 'claude') == 'claude':
            by_id.setdefault(item.get('id'), []).append(item)
    descriptors = _descriptors(DESKTOP_ROOT if descriptor_root is None else descriptor_root)
    by_desktop = {}
    active = {}
    for descriptor in descriptors:
        desktop = descriptor.get('sessionId')
        current = descriptor.get('cliSessionId')
        if not _identity(desktop) or not _identity(current):
            continue
        by_desktop.setdefault(desktop, []).append(descriptor)
        active.setdefault(current, set()).add(desktop)
    proposals = []
    for desktop, copies in by_desktop.items():
        descriptor = copies[0]
        keys = ('cliSessionId', 'cwd', 'rewindEdges')
        if any(any(copy.get(key) != descriptor.get(key) for key in keys) for copy in copies[1:]):
            continue
        current = descriptor['cliSessionId']
        project = _project(descriptor.get('cwd'))
        edges = descriptor.get('rewindEdges')
        if not project or not isinstance(edges, list) or not edges:
            continue
        parents = {}
        valid = True
        for edge in edges:
            if not isinstance(edge, dict):
                valid = False
                break
            parent, child = edge.get('parent'), edge.get('child')
            if (not _identity(parent) or not _identity(child) or parent == child
                    or not _identity(edge.get('forkPoint'))
                    or _project(edge.get('cwd')) != project
                    or (child in parents and parents[child] != edge)):
                valid = False
                break
            parents[child] = edge
        if not valid:
            continue
        chain = [current]
        chain_edges = []
        while chain[-1] in parents:
            edge = parents[chain[-1]]
            if edge['parent'] in chain:
                valid = False
                break
            chain.append(edge['parent'])
            chain_edges.append(edge)
        if not valid or len(chain) < 2:
            continue
        for sid in chain:
            candidates = by_id.get(sid, [])
            if len(candidates) != 1 or active.get(sid, set()) - {desktop}:
                valid = False
                break
            item = candidates[0]
            path = item.get('jsonl_path')
            if (not _in_project(item.get('project_path'), project) or not isinstance(path, str)
                    or not Path(path).is_file() or Path(path).stem != sid):
                valid = False
                break
        if valid:
            proposals.append((desktop, current, chain, chain_edges))
    # Cross-descriptor ownership conflicts must never silently hide a card.
    owners = {}
    for desktop, current, chain, edges in proposals:
        for sid in chain:
            owners.setdefault(sid, set()).add(desktop)
    chains = [proposal for proposal in proposals
              if all(len(owners[sid]) == 1 for sid in proposal[2])]
    return chains, by_id


def metadata_for_session(session_id, items, descriptor_root=None):
    """Return only relationship fields for a selected card (no implicit scan).

    The same fields `annotate_sessions` stamps on that card, without copying every card.
    """
    chains, by_id = _rewind_chains(items, descriptor_root)
    for desktop, current, chain, edges in chains:
        if session_id == current:
            return {'desktop_session_id': desktop,
                    'rewind_history': _rewind_history(chain, edges, by_id)}
        if session_id in chain[1:]:
            return {'desktop_session_id': desktop, 'rewind_current_session_id': current}
    return {}
    return {}


def side_chat_link(session_id, descriptor_root=None):
    """The parent a Desktop side chat was opened from, or None for any other session.

    The app marks a side chat with ``spawnedFrom.btw``; a title is never evidence, because a
    person can rename it. Answers ``{'records', 'parent_conversation_id', 'parent_records',
    'parent_title'}``, each record list oldest first. A record two conversations claim, or
    descriptors that disagree, answer None.
    """
    def records(descriptor):
        priors = descriptor.get('priorCliSessionIds')
        return _ordered_members([v for v in priors if _identity(v)] if isinstance(priors, list) else [],
                                descriptor.get('cliSessionId'))

    descriptors = [d for d in _descriptors(DESKTOP_ROOT if descriptor_root is None else descriptor_root)
                   if _identity(d.get('sessionId')) and _identity(d.get('cliSessionId'))]
    links = []
    for descriptor in descriptors:
        if session_id not in records(descriptor):
            continue
        spawn = descriptor.get('spawnedFrom')
        if not isinstance(spawn, dict) or spawn.get('btw') is not True or not _identity(spawn.get('sessionId')):
            return None
        links.append((descriptor['sessionId'], records(descriptor), spawn['sessionId']))
    if not links or any(link != links[0] for link in links[1:]):
        return None
    _, own, parent = links[0]
    parents = [d for d in descriptors if d['sessionId'] == parent]
    members, title = [], None
    for descriptor in parents:
        members += [r for r in records(descriptor) if r not in members]
        title = descriptor.get('title') if isinstance(descriptor.get('title'), str) else title
    return {'records': own, 'parent_conversation_id': parent, 'parent_records': members,
            'parent_title': title}


def _ordered_members(priors, current):
    """Return the descriptor's CLI session ids oldest to newest, current last."""
    members = []
    for value in priors:
        if value != current and value not in members:
            members.append(value)
    members.append(current)
    return members


def descriptor_memberships(descriptor_root=None):
    """Return every conversation a Desktop descriptor claims, without touching cards.

    A membership is the raw, descriptor-level answer to "which CLI session ids belong to
    this Desktop conversation": ``priorCliSessionIds`` in order, then ``cliSessionId``.
    ``relations`` names how each member follows its predecessor, and only an explicit
    ``rewindEdges`` entry can say ``rewind`` -- a prior without an edge is a plain
    ``continuation``. Fork and spawn pointers travel as lineage, never as membership.

    Nothing here inspects cards, so the caller still has to verify that each member
    resolves to exactly one card. Contradictory descriptors are dropped, not guessed at:
    the caller then sees no membership and keeps the records separate.
    """
    by_desktop = {}
    claimed = {}
    for descriptor in _descriptors(DESKTOP_ROOT if descriptor_root is None else descriptor_root):
        desktop = descriptor.get('sessionId')
        current = descriptor.get('cliSessionId')
        if not _identity(desktop) or not _identity(current):
            continue
        by_desktop.setdefault(desktop, []).append(descriptor)
        claimed.setdefault(current, set()).add(desktop)
    result = []
    for desktop, copies in by_desktop.items():
        descriptor = copies[0]
        keys = ('cliSessionId', 'cwd', 'rewindEdges', 'priorCliSessionIds')
        if any(any(copy.get(key) != descriptor.get(key) for key in keys) for copy in copies[1:]):
            continue  # Two stores disagree about the same conversation; trust neither.
        current = descriptor['cliSessionId']
        project = _project(descriptor.get('cwd'))
        if not project:
            continue
        priors = descriptor.get('priorCliSessionIds')
        if priors is None:
            priors = []
        if not isinstance(priors, list) or not all(_identity(value) for value in priors):
            continue  # Unreadable lineage is not a reason to invent one.
        edges = descriptor.get('rewindEdges')
        if edges is None:
            edges = []
        if not isinstance(edges, list):
            continue
        parents = {}
        valid = True
        for edge in edges:
            if not isinstance(edge, dict):
                valid = False
                break
            parent, child = edge.get('parent'), edge.get('child')
            if (not _identity(parent) or not _identity(child) or parent == child
                    or not _identity(edge.get('forkPoint'))
                    or _project(edge.get('cwd')) != project
                    or (child in parents and parents[child] != parent)):
                valid = False
                break
            parents[child] = parent
        if not valid:
            continue
        members = _ordered_members(priors, current)
        relations = {}
        for index, member in enumerate(members[1:], start=1):
            relations[member] = ('rewind' if parents.get(member) == members[index - 1]
                                 else 'continuation')
        for member in members:
            claimed.setdefault(member, set()).add(desktop)
        spawn = descriptor.get('spawnedFrom')
        spawned = spawn.get('sessionId') if isinstance(spawn, dict) else None
        forked = descriptor.get('forkedFromSessionId')
        result.append({
            'conversation_id': desktop,
            'members': members,
            'relations': relations,
            'current': current,
            'project': project,
            'forked_from_conversation_id': forked if _identity(forked) else None,
            'spawned_from_conversation_id': spawned if _identity(spawned) else None,
            # Desktop also uses spawnedFrom for a user-created side session.
            'explicit_user_fork': (_identity(forked) and spawned == forked
                                   and spawn.get('userFork') is True),
        })
    # A record two Desktop conversations both claim proves the evidence is wrong somewhere.
    # Dropping both memberships leaves the records separate instead of hiding one behind
    # the other, which is the only failure this layer is allowed to have.
    return [m for m in result if all(len(claimed.get(sid, ())) == 1 for sid in m['members'])]
