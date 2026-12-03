"""Verify phone login persistence against synthetic account data."""

import tempfile
import unittest
from pathlib import Path

from tgcf.login_state import save_user_session
from tgcf.state_store import EditConflict, atomic_json, read_json
from tgcf.web_ui.telegram_tools import account_login


class PhoneLoginTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.master_path = self.root / 'tgcf.config.json'
        self.accounts_path = self.root / 'tgcf.accounts.json'
        self.master = {'login': {'API_ID': 10, 'API_HASH': 'synthetic'}}
        self.accounts = {'user2': {'phone': '+10000000000', 'reuse_user1_api': True,
                                   'session_string': 'old', 'user_id': 123, 'label': 'Previous label'},
                         'assignments': {'route': 'user2'}}
        atomic_json(self.master_path, self.master)
        atomic_json(self.accounts_path, self.accounts)
        self.started = account_login(self.master, self.accounts, 'user2')
        self.result = {'session': 'fake-session', 'user_id': 123, 'name': 'Synthetic'}

    def save(self):
        save_user_session(self.root, 'user2', self.started, self.result,
                          phone_at_start='+10000000000')

    def test_updates_only_login_fields_and_preserves_a_concurrent_label_change(self):
        self.accounts['user2']['label'] = 'Renamed'
        atomic_json(self.accounts_path, self.accounts)
        self.save()
        accounts = read_json(self.accounts_path)
        self.assertEqual(accounts['user2']['session_string'], 'fake-session')
        self.assertEqual(accounts['user2']['label'], 'Renamed')
        self.assertEqual(accounts['assignments'], {'route': 'user2'})

    def test_wrong_telegram_identity_cannot_replace_the_assigned_slot(self):
        self.result['user_id'] = 999
        with self.assertRaisesRegex(ValueError, 'Wrong Telegram account'):
            self.save()
        self.assertEqual(read_json(self.accounts_path), self.accounts)

    def test_phone_change_requires_a_new_login(self):
        self.accounts['user2']['phone'] = '+10000000001'
        atomic_json(self.accounts_path, self.accounts)
        with self.assertRaisesRegex(EditConflict, 'settings changed'):
            self.save()
        self.assertEqual(read_json(self.accounts_path), self.accounts)

    def test_primary_api_change_invalidates_a_pending_shared_login(self):
        self.master['login']['API_HASH'] = 'new-synthetic'
        atomic_json(self.master_path, self.master)
        with self.assertRaisesRegex(EditConflict, 'settings changed'):
            self.save()
        self.assertEqual(read_json(self.accounts_path), self.accounts)
