"""Offline checks for suspension, explicit skip policy and delivery health."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock, Mock
from telethon.errors import PremiumAccountRequiredError
from tgcf.route_health import block, health, runnable, report, restriction
from tgcf.state_store import atomic_json


class RouteTests(unittest.TestCase):
    def test_suspension_preserves_route_and_allows_changed_owner(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, TGCF_STATE_ROOT=tmp, TGCF_ACCOUNT='user1'):
            route = {'connection_id': 'a', 'source': -10012, 'dest': [-10013], 'offset': 42}
            block(route, 'source_unavailable', 'Not joined')
            self.assertFalse(runnable(route, 'user1', health(tmp)))
            self.assertTrue(runnable(route, 'user2', health(tmp)))
            self.assertTrue(runnable(dict(route, source=-10014), 'user1', health(tmp)))
            self.assertEqual(route['offset'], 42)
            report('a', state='waiting')
            self.assertTrue(runnable(route, 'user1', health(tmp)))

    def test_unknown_errors_never_classified_for_skipping(self):
        self.assertIsNone(restriction(OSError('offline')))
        self.assertIsNone(restriction(TypeError('unrelated programming bug')))
        self.assertEqual(restriction(TypeError('Cannot use MessageMediaPaidMedia as file')), 'paid_media')


class ForwardTests(unittest.IsolatedAsyncioTestCase):
    async def run_route(self, root, *, skip=False, joined=True, error=None, source=-1000000010012):
        from tgcf import past
        from tgcf.config import Forward
        route = Forward(connection_id='a', source=source, dest=[-10013], offset=41)
        cfg = SimpleNamespace(login=SimpleNamespace(user_type=1, API_ID=1, API_HASH='synthetic'), forwards=[route], past=SimpleNamespace(delay=0))
        message = SimpleNamespace(id=42, chat_id=source, message='text', media=object(), is_reply=False)
        async def messages(*args, **kwargs):
            yield message
        client = AsyncMock()
        client.__aenter__.return_value = client
        client.get_dialogs.return_value = [SimpleNamespace(id=source, entity=SimpleNamespace(left=False, username=None))] if joined else []
        client.iter_messages = messages
        client.send_message.return_value = SimpleNamespace(id=99)
        sender = AsyncMock(side_effect=error or PremiumAccountRequiredError(None))
        tm = SimpleNamespace(reply_to=None, clear=Mock())
        atomic_json(Path(root)/'.tgcf_route_policies.json', {'a': {'skip_unavailable': skip}})
        with patch.dict(os.environ, TGCF_STATE_ROOT=root, TGCF_ACCOUNT='user1'), patch.object(past, 'CONFIG', cfg), patch.object(past.config, 'CONFIG', cfg), patch.object(past, 'TelegramClient', return_value=client), patch.object(past, 'get_SESSION', return_value='synthetic'), patch.object(past, 'clean_session_files'), patch.object(past.config, 'load_from_to', AsyncMock(return_value={source: [-10013]})), patch.object(past, 'apply_plugins', AsyncMock(return_value=tm)), patch.object(past, 'send_message_flood_safe', sender), patch.object(past, 'write_config'), patch.object(past, 'activity'), patch.object(past.st, 'stored', {}):
            await past.forward_job()
        return route, sender, client

    async def test_restriction_blocks_without_advancing_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            route, sender, client = await self.run_route(tmp)
            self.assertEqual(route.offset, 41)
            self.assertEqual(health(tmp)['a']['state'], 'blocked')
            self.assertEqual(health(tmp)['a']['blocked_message'], 42)
            client.send_message.assert_not_awaited()

    async def test_explicit_skip_preserves_link_and_advances(self):
        with tempfile.TemporaryDirectory() as tmp:
            route, sender, client = await self.run_route(tmp, skip=True)
            self.assertEqual(route.offset, 42)
            self.assertIn('https://t.me/c/10012/42', client.send_message.await_args.args[1])
            self.assertEqual(health(tmp)['a']['state'], 'caught_up')
            self.assertEqual(health(tmp)['a']['last_skipped_message'], 42)
            self.assertNotIn('last_success_at', health(tmp)['a'])
            self.assertIn('last_reference_at', health(tmp)['a'])

    async def test_left_chat_is_not_read_or_copied(self):
        with tempfile.TemporaryDirectory() as tmp:
            route, sender, client = await self.run_route(tmp, joined=False)
            sender.assert_not_awaited()
            self.assertEqual(route.offset, 41)
            self.assertEqual(health(tmp)['a']['reason'], 'source_unavailable')

    async def test_basic_group_restriction_does_not_save_unusable_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            route, _, client = await self.run_route(tmp, skip=True, source=-1234)
            self.assertEqual(route.offset, 41)
            self.assertEqual(health(tmp)['a']['state'], 'blocked')
            client.send_message.assert_not_awaited()

    async def test_network_failure_is_not_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(OSError):
                await self.run_route(tmp, skip=True, error=OSError('offline'))
            self.assertEqual(health(tmp)['a']['state'], 'error')


class DashboardTests(unittest.TestCase):
    def test_persistent_block_is_visible_when_another_route_runs(self):
        from tgcf.web_ui.dashboard import connection_rows
        master = {'forwards': [{'connection_id':'a', 'source':-10012, 'dest':[-10013]}]}
        rows = connection_rows(master, {'assignments': {'a':'user1'}}, {'user1': {'state':'running','connection_id':'other'}}, {}, {}, {}, {}, {}, {'a': {'state':'blocked','reason':'paid_media','last_success_at':100}})
        self.assertEqual(rows[0]['Status'], 'Blocked · paid media')
        self.assertNotEqual(rows[0]['Last successful transfer'], '—')
