"""Family metadata must work even when only one physical record is on screen."""
import unittest
from unittest.mock import patch

import tests  # noqa: F401
import server


class BranchFamilyTests(unittest.TestCase):
    def test_family_keeps_missing_parent_siblings_and_only_exposes_current_cards(self):
        records = {
            'old': ('child', 'new', 'missing'),
            'new': ('child', 'new', 'missing'),
            'sibling': ('sibling', 'sibling', 'missing'),
            'leaf': ('leaf', 'leaf', 'child'),
            'unrelated': ('unrelated', 'unrelated', None),
        }
        facts = {sid: {'conversation_id': cid, 'conversation_current_id': current,
                       'conversation_records': [{'id': name} for name, rec in records.items() if rec[0] == cid],
                       'branch_parent_id': parent} for sid, (cid, current, parent) in records.items()}
        items = [(sid, {'id': sid, 'source': 'codex', 'mtime': 1, 'custom_title': sid,
                        'jsonl_path': '/example/' + sid}) for sid in records]
        with patch.object(server, '_search_conversations', return_value=facts), patch.object(
                server, '_search_cache_items', return_value=items), patch.object(server, '_state', {}):
            for key in ['old', 'new', 'child']:
                family = server.branch_family(key)
                self.assertEqual(family['current'], 'child')
                self.assertEqual({c['id'] for c in family['cards']}, {'new', 'sibling', 'leaf'})
                card = next(c for c in family['cards'] if c['id'] == 'new')
                self.assertEqual(card['branch_parent_id'], 'missing')
                self.assertNotIn('jsonl_path', card)
            self.assertIsNone(server.branch_family('absent'))
            search_cards = server._search_result_cards([{'id': 'old', 'conversation_current_id': 'new'}])
            self.assertEqual({c['id'] for c in search_cards}, {'old', 'new'})
