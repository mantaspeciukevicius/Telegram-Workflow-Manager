import asyncio
import importlib.util
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telethon import events

from tgcf import config, live, plugins, storage
from tgcf.bot.utils import admin_protect
from tgcf.plugin_models import FileType, Filters, TextFilter
from tgcf.plugins.filter import TgcfFilter
from tgcf.state_store import atomic_json


class LiveSafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(storage.stored.clear)
        self.source = SimpleNamespace(text='edit marker', delete=AsyncMock())
        self.event = SimpleNamespace(chat_id=-100, id=1, message=self.source)
        self.copy = SimpleNamespace(delete=AsyncMock(), edit=AsyncMock())
        self.transformed = SimpleNamespace(text='updated caption', clear=Mock())
        self.settings = config.LiveSettings(delete_on_edit=self.source.text)
        for patcher in (
            patch.object(config, 'from_to', {-100: [-200]}),
            patch.object(config.CONFIG, 'live', self.settings),
            patch.object(live, 'apply_plugins', AsyncMock(return_value=self.transformed)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_edit_marker_cannot_delete_a_source_or_backup_if_sync_is_disabled(self):
        storage.stored[storage.EventUid(self.event)] = {-200: self.copy}

        await live.edited_message_handler(self.event)

        self.source.delete.assert_not_awaited()
        self.copy.delete.assert_not_awaited()
        self.copy.edit.assert_awaited_once_with('updated caption')

    async def test_opted_in_edit_marker_only_deletes_backup_copy(self):
        self.settings.delete_sync = True
        storage.stored[storage.EventUid(self.event)] = {-200: self.copy}
        with patch.object(live, 'send_message_flood_safe', AsyncMock()) as send:
            await live.edited_message_handler(self.event)
            await live.edited_message_handler(self.event)

        self.source.delete.assert_not_awaited()
        self.copy.delete.assert_awaited_once()
        send.assert_not_awaited()

    async def test_two_concurrent_edits_without_mapping_create_one_copy(self):
        async def send_copy(*_):
            await asyncio.sleep(0)
            return self.copy

        with patch.object(live, 'send_message_flood_safe', AsyncMock(side_effect=send_copy)) as send:
            await asyncio.gather(live.edited_message_handler(self.event), live.edited_message_handler(self.event))

        send.assert_awaited_once()
        self.copy.edit.assert_awaited_once_with('updated caption')
        self.assertIs(storage.stored[storage.EventUid(self.event)][-200], self.copy)

    async def test_live_destinations_merge_across_aliases(self):
        routes = [config.Forward(source='source', dest=[-200, -201]), config.Forward(source=-100, dest=[-200, -300])]

        async def resolve(_, peer):
            return -100 if peer == 'source' else peer

        with patch.object(config, 'get_id', AsyncMock(side_effect=resolve)):
            self.assertEqual(await config.load_from_to(None, routes, merge_sources=True), {-100: [-200, -201, -300]})
            self.assertEqual(await config.load_from_to(None, routes), {-100: [-200, -300]})


class FilterSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_invalid_filter_raises_instead_of_passing_message(self):
        text = TextFilter(regex=True, blacklist=['(', 'private'])
        message = SimpleNamespace(text='private', sender_id=1, file_type=FileType.NOFILE, clear=Mock())
        with patch.object(plugins, 'plugins', {'filter': TgcfFilter(Filters(text=text))}), \
             patch.object(plugins, 'TgcfMessage', return_value=message):
            with self.assertRaises(re.error):
                await plugins.apply_plugins(None)
        message.clear.assert_called_once()
        with self.assertRaisesRegex(ValueError, 'blacklist regex on line 1'):
            text.validate_patterns()

    def test_case_insensitive_regex_matches_uppercase_pattern(self):
        plugin = TgcfFilter(Filters(text=TextFilter(regex=True, blacklist=['PRIVATE'])))
        self.assertFalse(plugin.text_safe(SimpleNamespace(text='private')))


class BotPrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def test_group_command_cannot_display_admin_data(self):
        handler = AsyncMock()
        event = SimpleNamespace(sender_id=55, is_private=False, respond=AsyncMock())
        with patch.object(config, 'ADMINS', [55]), self.assertRaises(events.StopPropagation):
            await admin_protect(handler)(event)
        handler.assert_not_awaited()
        event.respond.assert_not_awaited()


class LiveWorkerCredentialsTests(unittest.TestCase):
    def test_removing_credentials_stops_running_live_job(self):
        worker_path = Path(__file__).resolve().parents[1] / 'app' / 'worker_service.py'
        spec = importlib.util.spec_from_file_location('live_safety_worker', worker_path)
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)
        login = {'API_ID': 123, 'API_HASH': 'synthetic', 'SESSION_STRING': 'synthetic', 'user_type': 1}
        child = Mock()
        child.poll.return_value = None
        with tempfile.TemporaryDirectory() as root:
            worker.ROOT = Path(root)
            master = worker.ROOT / 'tgcf.config.json'
            atomic_json(master, {'login': login, 'forwards': []})
            atomic_json(worker.ROOT / 'tgcf.accounts.json', {})
            atomic_json(worker.ROOT / '.tgcf_worker_modes.json', {'user1': {'mode': 'live'}})
            calls = 0

            def sleep(_):
                nonlocal calls
                calls += 1
                if calls == 1:
                    atomic_json(master, {'login': dict(login, SESSION_STRING=''), 'forwards': []})
                else:
                    worker.STOP = True

            with patch.object(worker.time, 'sleep', sleep), \
                 patch.object(worker.subprocess, 'Popen', return_value=child) as spawn, \
                 patch.object(worker, 'check_session', AsyncMock(side_effect=['authorized', 'not_logged_in'])):
                worker.account_service('user1')

        spawn.assert_called_once()
        child.terminate.assert_called_once()


if __name__ == '__main__':
    unittest.main()
