"""A Codex side chat exports as itself, not as the parent thread it was opened beside.

Codex Desktop records a side chat ("side conversation") like a user fork -- forked_from_id,
forked_from_ordinal_exclusive and a history_base into the parent's rollout -- plus
`attached_thread: true` and a harness message that opens it ("Side conversation boundary.").
Every export used to walk the parent's whole prefix first, count the harness message as a
human turn, and label every record with its source file. These fixtures are synthetic and
reproduce only that structure.
"""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import server
import session_logbook_cli as cli
from sources import antigravity, codex, codex_history, devin, kimi, pi

PARENT = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
SIDE = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
FORK = 'cccccccc-cccc-cccc-cccc-cccccccccccc'
PAGE = 'dddddddd-dddd-dddd-dddd-dddddddddddd'

PARENT_ASK = 'Parent task: rename the billing module everywhere'
PARENT_REPLY = 'Parent reply: renamed in twelve files'
SIDE_ASK = 'Side question: what does the retry flag do?'
SIDE_REPLY = 'Side reply: it retries a failed upload twice'
BOUNDARY = ('Side conversation boundary.\n\nEverything before this boundary is inherited history '
            'from the parent thread. It is reference context only. It is not your current task.\n\n'
            'Parent chat: {"threadId":"' + PARENT + '","hostId":"local"}')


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


class SideChatExportTests(unittest.TestCase):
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

    def side_chat(self, first_ordinal=None, branch=5):
        fork = {'forked_from_id': PARENT, 'forked_from_ordinal_exclusive': branch, 'attached_thread': True}
        return self.rollout('2026-01-02T11-00-00', SIDE, [
            noise(),
            user(BOUNDARY, turn_id='auto-compact-1', content_item_kinds=['unknown']),
            user('<environment_context>\n  <cwd>/Users/alice/my-app</cwd>\n</environment_context>'),
            user(SIDE_ASK), noise(), assistant(SIDE_REPLY + ' Detail.' * 200),
            user('Side question two'), assistant('Second side reply.' * 60)],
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
        with mock.patch.object(server, 'HANDOFF_WEB_BUDGET', 1300):
            text, info = server.handoff_text(path, 'web')
        self.assertEqual(info['mode'], 'compacted', info)
        surfaces['handoff for web, compacted'] = text
        return surfaces

    def assert_side_chat_only(self, surfaces):
        for name, text in surfaces.items():
            with self.subTest(surface=name):
                if 'compacted' not in name:
                    self.assertIn(SIDE_ASK, text)
                self.assertNotIn(PARENT_ASK, text)
                self.assertNotIn(PARENT_REPLY, text)
                # The harness boundary is never a human turn, in either export format.
                self.assertNotIn('## USER\nSide conversation boundary', text)
                self.assertNotRegex(text, r'USER [0-9T:-]+ ━+\n+Side conversation boundary')
                self.assertNotIn('[SOURCE ', text)
                self.assertNotIn('INHERITED from session', text)
                self.assertNotIn('CONTEXT_INCOMPLETE', text)
                self.assertIn(PARENT, text)  # the parent is named, never silently dropped
                if '━━ [U1]' in text:
                    first = text.split('━━ [U1]', 1)[1]
                    self.assertIn(SIDE_ASK, first.split('━━ [U2]', 1)[0])

    def test_every_export_holds_the_side_chat_and_names_its_parent(self):
        side = self.side_chat()
        history = codex_history.resolve(side)
        self.assertTrue(history['complete'], history['issues'])
        self.assertEqual([s['relation'] for s in history['segments']], ['inherited', 'current'])
        for index in ('off', str(self.root / 'history-index.sqlite3')):
            with self.subTest(history_index=index), \
                    mock.patch.dict(os.environ, {'SESSION_LOGBOOK_HISTORY_INDEX': index}):
                surfaces = self.exports(side)
                self.assert_side_chat_only(surfaces)
                for name in ('anchored download', 'handoff for local', 'cli context', 'cli observe',
                             'cli follow from a source cursor'):
                    self.assertIn(f'# SIDE CHAT OF SESSION: {PARENT} at ordinal 5', surfaces[name])
                    self.assertIn(f'# PARENT HISTORY NOT INCLUDED: {self.parent} L1-L5', surfaces[name])
                    self.assertIn('⚠ EVENT SIDE_CHAT_START', surfaces[name])
                self.assertIn('# SIDE_CHAT_OF: ' + json.dumps({'session_id': PARENT, 'ordinal_exclusive': 5}),
                              surfaces['cli context'])
                self.assertIn('# CONTEXT_COMPLETE: true', surfaces['cli context'])
                # [U#] numbers the side chat's own turns: two of them, the boundary not one.
                self.assertIn('# TURN_SLICE: U1-U2 (2 of 2 rendered turns)',
                              surfaces['cli context --last-turns'])
                self.assertIn(f'Side chat of Codex session {PARENT} (opened at record 5)',
                              surfaces['markdown copy'])
                self.assertIn('⚠ EVENT SIDE_CHAT_START', surfaces['handoff for web, compacted'])
        # The index branch really ran: the plan reads the warm index, not resolve().
        from sources import history_index
        with mock.patch.dict(os.environ, {'SESSION_LOGBOOK_HISTORY_INDEX': str(self.root / 'history-index.sqlite3')}):
            self.assertEqual(history_index.plan(side, codex_history.resolve).get('cache'), 'hit')

    def test_reader_keeps_the_inherited_history_and_its_fork_navigation(self):
        """Only exports narrow. The reader still shows the parent's turns and jumps past them."""
        side = self.side_chat()
        conv = codex.extract_conversation(side)
        users = [t['text'] for t in conv['turns'] if t['type'] == 'user']
        self.assertEqual(users, [PARENT_ASK, SIDE_ASK, 'Side question two'])
        self.assertEqual(conv['fork_user_index'], 1)
        self.assertEqual(conv['forked_from'], {'session_id': PARENT, 'ordinal_exclusive': 5})
        self.assertEqual([f['relation'] for f in conv['source_files']], ['inherited', 'current'])

    def test_unreachable_parent_still_exports_a_complete_side_chat(self):
        """A parent page that is gone only affects what the export already leaves out."""
        side = self.side_chat()
        self.parent.unlink()
        history = codex_history.resolve(side)
        self.assertFalse(history['complete'])
        scoped = codex_history.export_scope(side, history)
        self.assertTrue(scoped['complete'], scoped['issues'])
        self.assertEqual([i['reason'] for i in scoped['parent_history']['issues']],
                         [i['reason'] for i in history['issues']])
        context = self.run_cli('context', str(side))
        self.assertIn('# CONTEXT_COMPLETE: true', context)
        self.assertIn('# PARENT HISTORY NOT FOUND HERE: ', context)
        self.assertIn(SIDE_ASK, json.loads(self.run_cli('observe', str(side)))['conversation'])

    def test_side_chat_whose_own_start_is_unproven_stays_incomplete(self):
        """The prefix issue moves aside only when the side chat starts at the branch point.

        Here the recorded branch point (3) disagrees with where the side chat's own records
        start (5), so nothing proves that none of its own records are missing.
        """
        # A start that disagrees with its own boundary is reported, never moved aside.
        late = self.side_chat(first_ordinal=9)
        self.assertFalse(codex_history.export_scope(late, codex_history.resolve(late))['complete'])
        side = self.side_chat(branch=3)
        self.parent.unlink()
        history = codex_history.resolve(side)
        self.assertTrue(history['issues'])
        self.assertTrue(all(i['reason'] == 'unverified_parent_history' for i in history['issues']))
        scoped = codex_history.export_scope(side, history)
        self.assertFalse(scoped['complete'])
        self.assertEqual(scoped['parent_history']['issues'], [])
        self.assertIn('# CONTEXT_COMPLETE: false', self.run_cli('context', str(side)))

    def test_plain_user_fork_still_exports_its_inherited_prefix(self):
        """No attached_thread, no boundary: a deliberate fork keeps today's export."""
        fork = self.rollout('2026-01-02T12-00-00', FORK, [user('Fork own question')],
                            base=(self.parent, 5),
                            meta_extra={'forked_from_id': PARENT, 'forked_from_ordinal_exclusive': 5})
        self.assertIsNone(codex_history.export_scope(fork, codex_history.resolve(fork))['side_chat'])
        anchored = server.anchored_download(fork)[1]
        self.assertIn(PARENT_ASK, anchored)
        self.assertIn(f'[SOURCE {self.parent} INHERITED from session {PARENT}]', anchored)
        self.assertIn(f'# FORKED FROM SESSION: {PARENT} at ordinal 5', anchored)
        self.assertNotIn('SIDE CHAT', anchored)
        self.assertIn(PARENT_ASK, server.markdown_transcript(fork))
        context = self.run_cli('context', str(fork))
        self.assertIn(PARENT_ASK, context)
        self.assertNotIn('# SIDE_CHAT_OF', context)

    def test_later_page_of_a_side_chat_still_exports_as_the_side_chat(self):
        """A continuation page can omit the fork declaration; the opening page still decides."""
        side = self.side_chat()
        later = self.rollout('2026-01-02T13-00-00', SIDE, [user('Side follow-up on page two')],
                             base=(side, 9))
        later = later.rename(later.with_name(later.stem + '_' + PAGE + '.jsonl'))
        scoped = codex_history.export_scope(later, codex_history.resolve(later))
        self.assertEqual(scoped['side_chat'], {'session_id': PARENT, 'ordinal_exclusive': 5})
        self.assertEqual([s['relation'] for s in scoped['segments']], ['continuation', 'current'])
        anchored = server.anchored_download(later)[1]
        self.assertIn('Side follow-up on page two', anchored)
        self.assertIn(SIDE_ASK, anchored)
        self.assertNotIn(PARENT_ASK, anchored)


if __name__ == '__main__':
    unittest.main()
