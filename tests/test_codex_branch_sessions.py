"""A Codex branch session (a user fork or a side chat) is read as itself everywhere.

Codex records a user fork and a Codex Desktop side chat the same way: forked_from_id,
forked_from_ordinal_exclusive and a history_base into the parent's rollout, with only the
branch's own records in its file. A side chat adds `attached_thread: true` and opens with a
harness message ("Side conversation boundary."). Everything before the branch point belongs
to the parent: exports, search, card previews and completeness use the branch's own records
and point at the parent; the reader still shows the parent's part and opens at the branch.
These fixtures are synthetic and reproduce only that structure.
"""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
import server
import session_logbook_cli as cli
from sources import antigravity, codex, codex_history, devin, kimi, pi

PARENT = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
BRANCH = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
PAGE = 'dddddddd-dddd-dddd-dddd-dddddddddddd'

PARENT_ASK = 'Parent task: rename the billing module everywhere'
PARENT_REPLY = 'Parent reply: renamed in twelve files'
BRANCH_ASK = 'Branch question: what does the retry flag do?'
BRANCH_REPLY = 'Branch reply: it retries a failed upload twice'
BOUNDARY = ('Side conversation boundary.\n\nEverything before this boundary is inherited history '
            'from the parent thread. It is reference context only. It is not your current task.\n\n'
            'Parent chat: {"threadId":"' + PARENT + '","hostId":"local"}')
KINDS = ('side_chat', 'fork')
START = '--- The side chat starts here ---'


def user(text, **passthrough):
    payload = {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': text}]}
    if passthrough:
        payload['internal_chat_message_metadata_passthrough'] = passthrough
    return {'type': 'response_item', 'payload': payload}


def assistant(text):
    return {'type': 'response_item', 'payload': {
        'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': text}]}}


def noise():
    return {'type': 'event_msg', 'payload': {'type': 'token_count', 'info': None}}


class BranchSessionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name).resolve()
        self.sessions = root / 'codex' / '2026' / '01' / '02'
        self.sessions.mkdir(parents=True)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        # Every source root is repointed, not only Codex's (see CLAUDE.md section 9).
        for target, name, value in [
                (server, 'PROJECTS_DIR', root / 'claude'),
                (server, 'STATE_FILE', root / 'state.json'),
                (server, 'SCAN_CACHE_FILE', root / 'scan-cache.json'),
                (server, 'SCAN_CACHE_BACKUP_DIR', root / 'scan-backups'),
                (server, 'BACKUP_DIR', root / 'backups'),
                (server, '_cache', {}), (server, '_state', {}), (server, '_state_loaded', True),
                (codex, 'CODEX_ROOT', root / 'codex'),
                (codex, 'CODEX_ARCHIVED_ROOT', root / 'codex-archive'),
                (codex, 'SESSION_INDEX_PATH', root / 'codex-index.jsonl'),
                (kimi, 'KIMI_HOME', root / 'kimi'),
                (kimi, 'KIMI_SESSIONS_ROOT', root / 'kimi' / 'sessions'),
                (antigravity, 'AG_ROOT', root / 'antigravity'),
                (antigravity, 'AG_BRAIN', root / 'antigravity' / 'brain'),
                (antigravity, 'AG_SUMMARIES', root / 'antigravity' / 'summaries.pb'),
                (pi, 'PI_SESSIONS_ROOT', root / 'pi'),
                (devin, 'DEVIN_ROOT', root / 'devin')]:
            stack.enter_context(mock.patch.object(target, name, value))
        stack.enter_context(mock.patch.dict(os.environ, {
            'SESSION_LOGBOOK_HISTORY_INDEX': 'off',
            'SESSION_LOGBOOK_EVENTS': str(root / 'events.sqlite3'),
            'SESSION_LOGBOOK_SEARCH_TEXT': str(root / 'search-text')}))
        self.parent = self.rollout('2026-01-02T10-00-00', PARENT, [
            user(PARENT_ASK), noise(), assistant(PARENT_REPLY), noise()])

    def rollout(self, stamp, sid, rows, base=None, meta_extra=None, first_ordinal=None):
        """Write a paginated rollout; `base` = (prior path, records of it to inherit)."""
        meta = {'id': sid, 'session_id': sid, 'cwd': '/Users/alice/my-app',
                'timestamp': stamp[:10] + 'T00:00:00Z', 'history_mode': 'paginated',
                'source': 'vscode', 'thread_source': 'user'}
        ordinal = 0
        if base:
            prior, count = base
            selected = codex_history.read_segment(prior)[0][:count]
            ordinal = selected[-1]['record']['ordinal'] + 1
            meta['history_base'] = {'thread_id': selected[0]['record']['payload']['id'],
                                    'end_ordinal_exclusive': ordinal,
                                    'end_byte_offset': selected[-1]['end']}
        meta.update(meta_extra or {})
        if first_ordinal is not None:
            ordinal = first_ordinal
        path = self.sessions / f'rollout-{stamp}-{sid}.jsonl'
        records = [{'type': 'session_meta', 'payload': meta}, *rows]
        path.write_text(''.join(json.dumps({**row, 'ordinal': ordinal + i,
                                            'timestamp': f'{stamp[:10]}T00:00:{i:02d}.000Z'}) + '\n'
                                for i, row in enumerate(records)))
        return path

    def branch(self, kind='side_chat', first_ordinal=None, at=5):
        """A branch of the parent after its 5th record; a side chat opens with the boundary."""
        fork = {'forked_from_id': PARENT, 'forked_from_ordinal_exclusive': at}
        opening = [noise()]
        if kind == 'side_chat':
            fork['attached_thread'] = True
            opening.append(user(BOUNDARY, turn_id='auto-compact-1', content_item_kinds=['unknown']))
        return self.rollout('2026-01-02T11-00-00', BRANCH, [
            *opening,
            user('<environment_context>\n  <cwd>/Users/alice/my-app</cwd>\n</environment_context>'),
            user(BRANCH_ASK), noise(), assistant(BRANCH_REPLY + ' Detail.' * 200),
            user('Branch question two'), assistant('Second branch reply.' * 60)],
            base=(self.parent, 5), meta_extra=fork, first_ordinal=first_ordinal)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        self.assertEqual(code, 0, err.getvalue())
        return out.getvalue()

    def exports(self, path):
        """Every export surface, by name: the dashboard routes and the Agent CLI commands."""
        target = str(path)
        surfaces = {
            'markdown copy': server.markdown_transcript(path),
            'anchored download': server.anchored_download(path)[1],
            'handoff for web': server.handoff_text(path, 'web')[0],
            'handoff for local': server.handoff_text(path, 'local')[0],
            'cli context': self.run_cli('context', target),
            'cli context --handoff': self.run_cli('context', target, '--handoff'),
            'cli context --last-turns': self.run_cli('context', target, '--last-turns', '2'),
            'cli follow': self.run_cli('follow', target, '--cursor-line', '2'),
            'cli follow from a source cursor': self.run_cli('follow', target, '--cursor-line', '2',
                                                            '--cursor-source-path', target),
            'cli observe': json.loads(self.run_cli('observe', target))['conversation'],
        }
        # A web handoff too long for a chat is compacted from the anchored body instead.
        with mock.patch.object(server, 'HANDOFF_WEB_BUDGET', 2600):
            text, info = server.handoff_text(path, 'web')
        self.assertEqual(info['mode'], 'compacted', info)
        surfaces['handoff for web, compacted'] = text
        return surfaces

    def assert_branch_only(self, surfaces):
        for name, text in surfaces.items():
            with self.subTest(surface=name):
                if 'compacted' not in name:
                    self.assertIn(BRANCH_ASK, text)
                # A side chat quotes the parent's last exchange above its own part; a fork does not.
                own = text.split(START)[-1]
                if START in text:
                    self.assertIn('> ' + PARENT_ASK, text)
                    self.assertIn('> ' + PARENT_REPLY, text)
                self.assertNotIn(PARENT_ASK, own)
                self.assertNotIn(PARENT_REPLY, own)
                # The harness boundary is never a human turn, in either export format.
                self.assertNotIn('## USER\nSide conversation boundary', text)
                self.assertNotRegex(text, r'USER [0-9T:-]+ ━+\n+Side conversation boundary')
                self.assertNotIn('[SOURCE ', text)
                self.assertNotIn('INHERITED from session', text)
                self.assertNotIn('CONTEXT_INCOMPLETE', text)
                self.assertIn(PARENT, text)  # the parent is pointed at, never silently dropped
                if '━━ [U1]' in text:
                    first = text.split('━━ [U1]', 1)[1]
                    self.assertIn(BRANCH_ASK, first.split('━━ [U2]', 1)[0])

    def test_handoff_scopes_compacted_items_and_recovers_the_selected_one(self):
        prompt = user(BRANCH_ASK)
        prompt['payload']['id'] = 'own'
        receipt = {'id': 'receipt', 'type': 'function_call_output', 'output': 'relevant receipt'}
        snapshot = {'type': 'compacted', 'payload': {'replacement_history': [
            dict(user(PARENT_ASK)['payload'], id='not-ours'), prompt['payload'], receipt,
            {'type': 'compaction', 'encrypted_content': 'opaque'}]}}
        path = self.rollout('2026-01-02T11-00-00', BRANCH, [
            prompt, {'type': 'response_item', 'payload': receipt}, snapshot, user('latest ask')],
            base=(self.parent, 5), meta_extra={'forked_from_id': PARENT, 'forked_from_ordinal_exclusive': 5})
        out = self.run_cli('context', str(path), '--handoff')
        self.assertEqual(out.count(BRANCH_ASK), 1)
        self.assertIn(PARENT, out)
        self.assertNotIn(PARENT_ASK, out)
        self.assertNotIn('opaque', out)
        self.assertIn('encrypted summary unavailable', out)
        self.assertIn('[L4] [--item payload.replacement_history.2] RESULT: relevant receipt', out)
        self.assertIn('[L5] USER: latest ask', out)
        evidence = self.run_cli('evidence', str(path), '--line', '4', '--item', 'payload.replacement_history.2')
        self.assertIn('relevant receipt', evidence)
        self.assertNotIn(PARENT_ASK, evidence)
        self.assertNotIn('opaque', evidence)

    def test_every_export_holds_the_branch_and_points_at_its_parent(self):
        for kind in KINDS:
            branch = self.branch(kind)
            lineage = {'session_id': PARENT, 'ordinal_exclusive': 5, 'kind': kind}
            history = codex_history.resolve(branch)
            self.assertTrue(history['complete'], history['issues'])
            self.assertEqual([s['relation'] for s in history['segments']], ['inherited', 'current'])
            sentence = codex_history.branch_sentence(lineage)
            for index in ('off', str(self.root / f'history-index-{kind}.sqlite3')):
                with self.subTest(kind=kind, history_index=index), \
                        mock.patch.dict(os.environ, {'SESSION_LOGBOOK_HISTORY_INDEX': index}):
                    surfaces = self.exports(branch)
                    self.assert_branch_only(surfaces)
                    # Reads that begin at the side chat's start carry the quote; a slice or a
                    # later cursor does not.
                    quoting = {name for name, text in surfaces.items() if START in text}
                    self.assertEqual(quoting, set() if kind == 'fork' else {
                        'markdown copy', 'anchored download', 'handoff for web', 'handoff for local',
                        'handoff for web, compacted', 'cli context', 'cli context --handoff',
                        'cli observe'})
                    label = ' (Codex side chat)' if kind == 'side_chat' else ''
                    for name in ('anchored download', 'handoff for local', 'cli context',
                                 'cli observe', 'cli follow from a source cursor'):
                        self.assertIn(f'# FORKED FROM SESSION: {PARENT} at ordinal 5{label}\n',
                                      surfaces[name])
                        self.assertIn('# ' + sentence, surfaces[name])
                        self.assertIn(f'# PARENT HISTORY NOT INCLUDED: {self.parent} L1-L5', surfaces[name])
                    self.assertIn('# BRANCH_OF: ' + json.dumps(lineage), surfaces['cli context'])
                    self.assertIn('# CONTEXT_COMPLETE: true', surfaces['cli context'])
                    # [U#] numbers the branch's own turns: two of them, the boundary not one.
                    self.assertIn('# TURN_SLICE: U1-U2 (2 of 2 rendered turns)',
                                  surfaces['cli context --last-turns'])
                    self.assertIn(sentence, surfaces['markdown copy'])
                    self.assertIn(sentence, surfaces['handoff for web, compacted'])
                    marked = 'SIDE_CHAT_START' in surfaces['anchored download']
                    self.assertEqual(marked, kind == 'side_chat')
            # The index branch really ran: the plan reads the warm index, not resolve().
            from sources import history_index
            with mock.patch.dict(os.environ, {'SESSION_LOGBOOK_HISTORY_INDEX':
                                              str(self.root / f'history-index-{kind}.sqlite3')}):
                self.assertEqual(history_index.plan(branch, codex_history.resolve).get('cache'), 'hit')
            branch.unlink()

    def test_reader_keeps_the_inherited_part_and_its_branch_navigation(self):
        """The reader still shows the parent's turns, labelled, and opens at the branch."""
        for kind in KINDS:
            with self.subTest(kind=kind):
                branch = self.branch(kind)
                conv = codex.extract_conversation(branch)
                users = [t['text'] for t in conv['turns'] if t['type'] == 'user']
                self.assertEqual(users, [PARENT_ASK, BRANCH_ASK, 'Branch question two'])
                self.assertEqual(conv['fork_user_index'], 1)
                self.assertEqual(conv['forked_from'], {'session_id': PARENT, 'ordinal_exclusive': 5})
                self.assertEqual(conv['branch']['kind'], kind)
                self.assertEqual([f['relation'] for f in conv['source_files']], ['inherited', 'current'])
                self.assertTrue(conv['context_complete'])
                branch.unlink()

    def test_card_preview_starts_at_the_first_thing_the_person_asked(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                branch = self.branch(kind)
                card = codex.extract_metadata(branch)
                self.assertEqual(card['first_user_msg'], BRANCH_ASK)
                self.assertFalse(any('Side conversation boundary' in m['text'] for m in card['recent_msgs']))
                self.assertEqual(card['user_turn_count'], 2)
                branch.unlink()

    def test_card_finds_the_first_question_past_a_long_opening(self):
        """Codex Desktop writes tens of KB before the first question; a branch adds more.

        The card reads a 64 KB head and a 300 KB tail. With the side chat's boundary no longer
        standing in for a person's message, the first question has to be found past the head.
        """
        opening = {'type': 'response_item', 'payload': {
            'type': 'message', 'role': 'developer',
            'content': [{'type': 'input_text', 'text': 'Synthetic instructions. ' * 4000}]}}
        bulk = [{'type': 'response_item', 'payload': {
            'type': 'function_call_output', 'call_id': f'c{n}', 'output': 'x' * 40000}}
            for n in range(10)]
        for kind, sid in (('side_chat', BRANCH), ('plain', PAGE)):
            with self.subTest(kind=kind):
                rows = [opening, user(BRANCH_ASK), *bulk, assistant(BRANCH_REPLY)]
                if kind == 'side_chat':
                    rows.insert(0, user(BOUNDARY, turn_id='auto-compact-1', content_item_kinds=['unknown']))
                    meta = {'forked_from_id': PARENT, 'forked_from_ordinal_exclusive': 5,
                            'attached_thread': True}
                    path = self.rollout('2026-01-02T15-00-00', sid, rows, base=(self.parent, 5),
                                        meta_extra=meta)
                else:
                    path = self.rollout('2026-01-02T16-00-00', sid, rows)
                self.assertGreater(path.stat().st_size, codex.HEAD_BUFFER + codex.TAIL_BUFFER)
                self.assertEqual(codex.extract_metadata(path)['first_user_msg'], BRANCH_ASK)

    def test_search_finds_a_branch_by_its_own_words_only(self):
        """Words only the parent said find the parent; the boundary text finds nothing."""
        for kind in KINDS:
            with self.subTest(kind=kind):
                branch = self.branch(kind)
                found = {text: [m for m in codex_history.iter_messages(branch) if text in m[3]]
                         for text in ('billing module', 'retry flag', 'Side conversation boundary')}
                self.assertEqual(found['billing module'], [])
                self.assertEqual(len(found['retry flag']), 1)
                self.assertEqual(found['Side conversation boundary'], [])
                branch.unlink()

    def test_unreachable_parent_leaves_the_branch_complete(self):
        """A parent that is gone only affects what every surface already leaves out."""
        for kind in KINDS:
            with self.subTest(kind=kind):
                branch = self.branch(kind)
                self.parent.rename(self.parent.with_suffix('.moved'))
                history = codex_history.resolve(branch)
                self.assertFalse(history['complete'])
                scoped = codex_history.export_scope(branch, history)
                self.assertTrue(scoped['complete'], scoped['issues'])
                self.assertEqual([i['reason'] for i in scoped['parent_history']['issues']],
                                 [i['reason'] for i in history['issues']])
                context = self.run_cli('context', str(branch))
                self.assertIn('# CONTEXT_COMPLETE: true', context)
                self.assertIn('# PARENT HISTORY NOT FOUND HERE: ', context)
                self.assertIn(BRANCH_ASK, json.loads(self.run_cli('observe', str(branch)))['conversation'])
                located = json.loads(self.run_cli('locate', str(branch)))
                self.assertTrue(located['context_complete'])
                self.assertEqual(located['branch']['kind'], kind)
                conv = codex.extract_conversation(branch)
                self.assertTrue(conv['context_complete'])
                self.assertTrue(conv['parent_history']['issues'])
                self.parent.with_suffix('.moved').rename(self.parent)
                branch.unlink()

    def test_branch_whose_own_start_is_unproven_stays_incomplete(self):
        """The parent's issue moves aside only when the branch starts at the branch point.

        Here the recorded branch point (3) disagrees with where the branch's own records
        start (5), so nothing proves that none of its own records are missing.
        """
        # A start that disagrees with its own boundary is reported, never moved aside.
        late = self.branch(first_ordinal=9)
        self.assertFalse(codex_history.export_scope(late, codex_history.resolve(late))['complete'])
        branch = self.branch(at=3)
        self.parent.unlink()
        history = codex_history.resolve(branch)
        self.assertTrue(history['issues'])
        self.assertTrue(all(i['reason'] == 'unverified_parent_history' for i in history['issues']))
        scoped = codex_history.export_scope(branch, history)
        self.assertFalse(scoped['complete'])
        self.assertEqual(scoped['parent_history']['issues'], [])
        self.assertIn('# CONTEXT_COMPLETE: false', self.run_cli('context', str(branch)))

    def test_later_page_of_a_branch_still_exports_as_the_branch(self):
        """A continuation page can omit the fork declaration; the opening page still decides."""
        branch = self.branch()
        later = self.rollout('2026-01-02T13-00-00', BRANCH, [user('Branch follow-up on page two')],
                             base=(branch, 9))
        later = later.rename(later.with_name(later.stem + '_' + PAGE + '.jsonl'))
        scoped = codex_history.export_scope(later, codex_history.resolve(later))
        self.assertEqual(scoped['branch'], {'session_id': PARENT, 'ordinal_exclusive': 5,
                                            'kind': 'side_chat'})
        self.assertEqual([s['relation'] for s in scoped['segments']], ['continuation', 'current'])
        anchored = server.anchored_download(later)[1]
        self.assertIn('Branch follow-up on page two', anchored)
        self.assertIn(BRANCH_ASK, anchored)
        self.assertNotIn(PARENT_ASK, anchored.split(START)[-1])

    def test_with_parent_includes_the_parent_for_a_side_chat_only(self):
        branch = self.branch()
        for text in (server.markdown_transcript(branch, True), server.anchored_download(branch, True)[1],
                     server.handoff_text(branch, 'web', True)[0],
                     self.run_cli('context', str(branch), '--with-parent')):
            self.assertIn("That session's part is included here at your request", text)
            self.assertIn(PARENT_ASK, text)
            self.assertIn(BRANCH_ASK, text)
            self.assertNotIn(START, text)
        self.assertIn(f'INHERITED from session {PARENT}', server.anchored_download(branch, True)[1])

    def test_an_injected_skill_body_is_folded_like_claude_s(self):
        path = self.rollout('2026-01-02T12-00-00', PAGE, [
            user('Use the orchard skill'), user('<skill>\n<name>orchard</name>\nLong body\n</skill>', content_item_kinds=['skills.body'])])
        self.assertEqual([t['type'] for t in codex.extract_conversation(path)['turns']], ['user', 'skill'])

    def test_sessions_that_are_not_branches_are_returned_unchanged(self):
        """A plain session, a continuation and a sub-agent keep their whole history."""
        page = self.rollout('2026-01-02T12-00-00', PARENT, [user('Parent page two')],
                            base=(self.parent, 5))
        spawned = self.rollout('2026-01-02T14-00-00', BRANCH, [user('Sub-agent task')], meta_extra={
            'forked_from_id': PARENT, 'parent_thread_id': PARENT,
            'source': {'subagent': {'thread_spawn': {'parent_thread_id': PARENT}}}})
        for path in (self.parent, page, spawned):
            with self.subTest(path=path.name):
                history = codex_history.resolve(path)
                scoped = codex_history.export_scope(path, history)
                self.assertIsNone(scoped['branch'])
                self.assertEqual(scoped['records'], history['records'])
                self.assertEqual(scoped['issues'], history['issues'])
        self.assertIn(PARENT_ASK, server.anchored_download(page)[1])


if __name__ == '__main__':
    unittest.main()
