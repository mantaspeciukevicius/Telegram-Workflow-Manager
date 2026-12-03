"""Exercise route binding and partial history delivery with no Telegram client."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tgcf.backup_routes import save_connection
from tgcf.config import Forward
from tgcf.route_health import HistoryReceipts, history_binding, history_route_current, prune_history_receipts
from tgcf.state_store import atomic_json, read_json


class RouteSafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.master = self.root / 'tgcf.config.json'
        self.accounts = self.root / 'tgcf.accounts.json'
        self.route = Forward(connection_id='route', source=-123, dest=[-456], offset=900).dict()
        atomic_json(self.master, {'forwards': [self.route]})
        atomic_json(self.accounts, {'assignments': {'route': 'user1'}})

    def test_change_source_resets_current_and_pending_offsets(self):
        pending = self.root / '.tgcf_offset_requests.json'
        atomic_json(pending, {'route': 950, 'other': 10})
        current = dict(self.route, offset=901)
        atomic_json(self.master, {'forwards': [current]})
        self.assertTrue(save_connection(self.root, self.route, {'source': -124}))
        actual = read_json(self.master)['forwards'][0]
        self.assertEqual((actual['source'], actual['offset']), (-124, 0))
        self.assertEqual(read_json(pending), {'other': 10})

    def test_edit_rejects_cycle_using_latest_routes_and_known_aliases(self):
        other = Forward(connection_id='other', source=-789, dest=['@source']).dict()
        atomic_json(self.master, {'forwards': [self.route, other]})
        with self.assertRaisesRegex(ValueError, 'forwarding loop'):
            save_connection(self.root, self.route, {'dest': [-789]},
                            [{'ID': -123, 'Username': 'source'}])
        self.assertEqual(read_json(self.master)['forwards'][0], self.route)

    async def test_stale_or_paused_route_stops_before_send(self):
        from tgcf import past

        binding = history_binding(self.route)
        self.assertTrue(history_route_current(self.root, 'user1', 'route', binding))
        sender = AsyncMock()
        with patch.dict(os.environ, TGCF_STATE_ROOT=str(self.root), TGCF_ACCOUNT='user1',
                        TGCF_HISTORY_BINDING=json.dumps(binding)), patch.object(past, 'send_message', sender):
            for master, accounts, paused in (
                ({'forwards': [dict(self.route, dest=[-789])]}, {'route': 'user1'}, False),
                ({'forwards': [dict(self.route, use_this=False)]}, {'route': 'user1'}, False),
                ({'forwards': []}, {'route': 'user1'}, False),
                ({'forwards': [self.route]}, {'route': 'user2'}, False),
                ({'forwards': [self.route]}, {'route': 'user1'}, True),
            ):
                atomic_json(self.master, master)
                atomic_json(self.accounts, {'assignments': accounts})
                atomic_json(self.root / '.tgcf_paused_users.json', {'user1': paused})
                with self.assertRaises(past.HistoryRouteStopped):
                    await past.send_message_flood_safe(-456, SimpleNamespace(), 'route')
        sender.assert_not_awaited()

    def test_destination_receipts_survive_restart_and_prune_by_checkpoint(self):
        binding = history_binding(self.route)
        first = HistoryReceipts(self.root, 'user1', 'route', binding, 'test fingerprint')
        first.record(901, -456, 12345)
        first.record(902, -456, 12346, 'unsupported_media')
        restarted = HistoryReceipts(self.root, 'user1', 'route', binding, 'test fingerprint')
        self.assertEqual(restarted.for_message(901), {'-456': {'id': 12345, 'reference': None}})
        self.assertEqual(HistoryReceipts(self.root, 'user1', 'route', binding, 'other').for_message(901), {})
        prune_history_receipts(self.root, 'route', through=901)
        self.assertEqual(restarted.for_message(901), {})
        self.assertEqual(restarted.for_message(902)['-456']['reference'], 'unsupported_media')

    async def test_history_retries_only_the_unsent_destination(self):
        from tgcf import past
        from tgcf.config import LoginConfig

        current = dict(self.route, dest=[-456, -789])
        atomic_json(self.master, {'forwards': [current]})
        forward = Forward.parse_obj(current)
        login = LoginConfig(API_ID=1, API_HASH='synthetic', user_type=1)
        config = SimpleNamespace(login=login, forwards=[forward], past=SimpleNamespace(delay=0))
        post = SimpleNamespace(id=901, chat_id=-123, message='fixture', media=None, is_reply=False)

        async def messages(*args, **kwargs):
            yield post

        client = AsyncMock()
        client.__aenter__.return_value = client
        client.get_dialogs.return_value = [SimpleNamespace(id=-123, entity=SimpleNamespace())]
        client.iter_messages = messages
        sender = AsyncMock(side_effect=[SimpleNamespace(id=100), OSError('offline'), SimpleNamespace(id=200)])
        tm = SimpleNamespace(clear=lambda: None)
        with patch.dict(os.environ, TGCF_STATE_ROOT=str(self.root), TGCF_ACCOUNT='user1',
                        TGCF_HISTORY_BINDING=json.dumps(history_binding(current))), \
             patch.object(past, 'CONFIG', config), patch.object(past.config, 'CONFIG', config), \
             patch.object(past, 'TelegramClient', return_value=client), patch.object(past, 'get_SESSION'), \
             patch.object(past, 'clean_session_files'), patch.object(past, 'write_config'), \
             patch.object(past.config, 'load_from_to', AsyncMock(return_value={-123: [-456, -789]})), \
             patch.object(past, 'apply_plugins', AsyncMock(return_value=tm)), \
             patch.object(past, 'send_message_flood_safe', sender), patch.object(past.st, 'stored', {}):
            with self.assertRaises(OSError):
                await past.forward_job()
            self.assertEqual(forward.offset, 900)
            await past.forward_job()
        self.assertEqual([call.args[0] for call in sender.await_args_list], [-456, -789, -789])
        self.assertEqual(forward.offset, 901)
