"""Verify invite deduplication and forwarding without Telegram access."""

import asyncio
import time
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from telethon.errors import ChatForwardsRestrictedError, ChatSendPhotosForbiddenError
from telethon.tl import functions, types

from tgcf import invite_inbox
from tgcf.invite_inbox import InboxState, InviteInbox, PENDING_TTL
from tgcf.invite_links import invite_keys
from tgcf.invite_migration import migrate_invite_destination
from tgcf.state_store import atomic_json, read_json


class FakeClient:
    def __init__(self, history=(), send_error=None, invite_previews=None, forward_error=None):
        self.history = history
        self.history_reads = 0
        self.requests = []
        self.checked_invites = []
        self.send_error = send_error
        self.forward_error = forward_error
        self.invite_previews = invite_previews or {}

    async def iter_messages(self, destination, *, min_id, reverse):
        self.history_reads += 1
        assert reverse
        for message in self.history:
            if message.id > min_id:
                yield message

    async def __call__(self, request):
        await asyncio.sleep(0)
        if isinstance(request, functions.messages.CheckChatInviteRequest):
            self.checked_invites.append(request.hash)
            preview = self.invite_previews.get(request.hash)
            if isinstance(preview, Exception):
                raise preview
            return preview or invite_preview()
        self.requests.append(request)
        if self.forward_error and isinstance(request, functions.messages.ForwardMessagesRequest):
            raise self.forward_error
        if self.send_error:
            raise self.send_error


def invite_preview(pricing=None):
    return types.ChatInvite(
        title="Example channel", photo=types.PhotoEmpty(id=0), participants_count=0, color=0,
        subscription_pricing=pricing,
    )


def telegram_message(message_id, text):
    return SimpleNamespace(id=message_id, raw_text=text)


class InviteMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.private = self.root / '.tgcf_invite_inbox'
        self.private.mkdir()
        self.old = -456
        self.replacement = -1000000000789
        self.config = {'enabled': True, 'destination': self.old, 'label': 'Invites', 'topic': None}
        self.config_path = self.root / invite_inbox.CONFIG_FILE
        atomic_json(self.config_path, self.config)

    def state(self, peer):
        state = InboxState(self.private / f'{peer}-0.sqlite')
        self.addCleanup(state.db.close)
        return state

    def test_move_preserves_scan_state_but_reindexes_destination_history(self):
        old = self.state(self.old)
        owner = 'user1:7'
        destination_owner = f'destination:{owner}'
        source = -123
        old.advance(owner, source, 42)
        old.index(destination_owner, self.old, {'chat:AlreadyIndexed'}, 900)
        old.complete(owner, source, 42, {'chat:AlreadyCopied'}, sent=True)
        old.exclude_paid('chat:AlreadyExcluded')
        pending = old.operation(owner, source, 43, {'chat:Pending'}, invite_inbox.DeliveryMode.FORWARD)

        self.assertTrue(migrate_invite_destination(self.root, self.config, self.replacement))
        self.assertEqual(read_json(self.config_path), {**self.config, 'destination': self.replacement})
        self.assertEqual(old.cursor(destination_owner, self.old), 900)

        migrated = self.state(self.replacement)
        self.assertEqual(migrated.cursor(owner, source), 42)
        self.assertIsNone(migrated.cursor(destination_owner, self.old))
        self.assertIsNone(migrated.cursor(destination_owner, self.replacement))
        self.assertEqual(migrated.copied, 1)
        self.assertEqual(migrated.unseen({'chat:AlreadyIndexed', 'chat:AlreadyCopied', 'chat:AlreadyExcluded'}), set())
        self.assertEqual(migrated.operation(owner, source, 43, {'chat:Pending'}, invite_inbox.DeliveryMode.FORWARD), pending)

    def test_move_leaves_changed_settings_and_unrelated_destination_state_alone(self):
        changed = {**self.config, 'label': 'Edited elsewhere'}
        atomic_json(self.config_path, changed)
        self.assertFalse(migrate_invite_destination(self.root, self.config, self.replacement))
        self.assertEqual(read_json(self.config_path), changed)
        self.assertFalse((self.private / f'{self.replacement}-0.sqlite').exists())

        self.state(self.old)
        unrelated = self.state(self.replacement)
        unrelated.index('destination:user1:7', self.replacement, {'chat:Unrelated'}, 99)
        with self.assertRaises(ValueError):
            migrate_invite_destination(self.root, changed, self.replacement)
        self.assertEqual(read_json(self.config_path), changed)
        self.assertEqual(unrelated.cursor('destination:user1:7', self.replacement), 99)
        self.assertEqual(unrelated.unseen({'chat:Unrelated'}), set())

    def test_move_recovers_if_state_was_copied_before_config_save_failed(self):
        old = self.state(self.old)
        old.advance('user1:7', -123, 42)
        with patch('tgcf.invite_migration.atomic_json', side_effect=OSError('offline')):
            with self.assertRaises(OSError):
                migrate_invite_destination(self.root, self.config, self.replacement)
        self.assertEqual(read_json(self.config_path), self.config)

        self.assertTrue(migrate_invite_destination(self.root, self.config, self.replacement))
        self.assertEqual(read_json(self.config_path)['destination'], self.replacement)
        self.assertEqual(self.state(self.replacement).cursor('user1:7', -123), 42)


class InviteInboxTests(unittest.IsolatedAsyncioTestCase):
    def test_only_a_finite_future_pause_deadline_is_active(self):
        now = 100
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertIsNone(invite_inbox.read_invite_pause_until(root, now))
            for value in (True, '200', 100, 99, float('inf'), float('nan'), None):
                with self.subTest(value=value):
                    atomic_json(root / invite_inbox.PAUSE_STATE_FILE, {'paused_until': value})
                    self.assertIsNone(invite_inbox.read_invite_pause_until(root, now))
            atomic_json(root / invite_inbox.PAUSE_STATE_FILE, {'paused_until': 200.5})
            self.assertEqual(invite_inbox.read_invite_pause_until(root, now), 200.5)

    async def test_saved_pause_blocks_scans_until_expiry_or_manual_resume(self):
        class EndOfTest(Exception):
            pass

        start = 100
        deadline = start + 48 * 60 * 60
        for resume_early in (False, True):
            with self.subTest(resume_early=resume_early), TemporaryDirectory() as directory:
                root = Path(directory)
                private = root / '.tgcf_invite_inbox'
                private.mkdir()
                cooldown = deadline + 60
                atomic_json(root / invite_inbox.CONFIG_FILE, {'enabled': True, 'destination': -100})
                atomic_json(private / 'rate_limits.json', {'user1': cooldown})
                atomic_json(root / invite_inbox.PAUSE_STATE_FILE, {'paused_until': deadline})
                state = InboxState(private / '-100-0.sqlite')
                try:
                    state.advance('user1:example', -101, 42)
                finally:
                    state.db.close()
                clock = [start]
                polls = []

                async def poll(inbox, account, master, accounts, retry_at, cooldown_path):
                    self.assertEqual(inbox.state.cursor('user1:example', -101), 42)
                    self.assertEqual(retry_at['user1'], cooldown)
                    polls.append((account, clock[0]))
                    return 'Watching joined groups and channels'

                async def advance(seconds):
                    if polls:
                        raise EndOfTest
                    self.assertEqual(clock[0], start)
                    status = invite_inbox.read_status(root)
                    self.assertEqual(status['state'], 'paused')
                    self.assertEqual(status['paused_until'], deadline)
                    self.assertEqual(status['next_check_at'], deadline)
                    atomic_json(root / 'tgcf.config.json', {})
                    atomic_json(root / 'tgcf.accounts.json', {})
                    if resume_early:
                        atomic_json(root / invite_inbox.PAUSE_STATE_FILE, {})
                        clock[0] += seconds
                    else:
                        clock[0] = deadline

                with patch.object(invite_inbox, '_poll_account', poll), patch.object(
                    invite_inbox, 'time', SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0])
                ), patch.object(invite_inbox.asyncio, 'sleep', advance):
                    with self.assertRaises(EndOfTest):
                        await invite_inbox.run(root)

                self.assertEqual(polls, [('user1', clock[0])])
                if resume_early:
                    self.assertGreater(clock[0], start)
                    self.assertLess(clock[0], deadline)
                else:
                    self.assertEqual(clock[0], deadline)
                self.assertEqual(invite_inbox.read_status(root)['state'], 'starting')

    async def test_rate_limit_retries_only_the_account_that_hit_it(self):
        class EndOfTest(Exception):
            pass

        seen = []
        clock = [1]

        async def poll(inbox, account, master, accounts, retry_at, cooldown_path):
            seen.append((account, clock[0]))
            if account == 'user1' and clock[0] == 1:
                retry_at[account] = clock[0] + 12
                return invite_inbox.RATE_LIMITED
            return 'Watching joined groups and channels'

        async def advance(seconds):
            if len(seen) == 4:
                raise EndOfTest
            clock[0] += seconds

        with TemporaryDirectory() as directory:
            root = Path(directory)
            atomic_json(root / invite_inbox.CONFIG_FILE, {'enabled': True, 'destination': -100})
            atomic_json(root / 'tgcf.config.json', {})
            atomic_json(root / 'tgcf.accounts.json', {})
            with patch.object(invite_inbox, '_poll_account', poll), patch.object(
                invite_inbox, 'time', SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0])
            ), patch.object(invite_inbox.asyncio, 'sleep', advance):
                with self.assertRaises(EndOfTest):
                    await invite_inbox.run(root)
            self.assertEqual(invite_inbox.read_status(root)['state'], 'watching')
        self.assertEqual(seen, [('user1', 1), ('user1', 13), ('user2', 121), ('user3', 241)])

    async def test_pacing_spaces_consecutive_rpc_requests(self):
        from telethon.sessions import StringSession

        client = invite_inbox.PacedInviteClient(StringSession(), 1, 'example')
        calls = []
        clock = [10]

        async def advance(seconds):
            clock[0] += seconds

        async def request(client, request, **kwargs):
            calls.append((request, clock[0]))

        with patch.object(invite_inbox, 'time', SimpleNamespace(monotonic=lambda: clock[0])), patch.object(
            invite_inbox.asyncio, 'sleep', advance
        ), patch.object(invite_inbox.TelegramClient, '__call__', request):
            await asyncio.gather(client('first chat'), client('second chat'), client('third chat'))
        self.assertEqual(calls, [('first chat', 10), ('second chat', 20), ('third chat', 30)])

    async def test_pause_started_during_pacing_blocks_the_queued_request(self):
        from telethon.sessions import StringSession

        with TemporaryDirectory() as directory:
            root = Path(directory)
            clock = [10]
            calls = []
            client = invite_inbox.PacedInviteClient(
                StringSession(), 1, 'example',
                active=lambda: invite_inbox.read_invite_pause_until(root, clock[0]) is None,
            )

            async def advance(seconds):
                atomic_json(root / invite_inbox.PAUSE_STATE_FILE, {'paused_until': clock[0] + 60})
                clock[0] += seconds

            async def request(client, request, **kwargs):
                calls.append(request)

            with patch.object(invite_inbox, 'time', SimpleNamespace(monotonic=lambda: clock[0])), patch.object(
                invite_inbox.asyncio, 'sleep', advance
            ), patch.object(invite_inbox.TelegramClient, '__call__', request):
                await client('before pause')
                with self.assertRaises(invite_inbox.InviteScanInterrupted):
                    await client('queued request')

            self.assertEqual(calls, ['before pause'])

    async def test_single_new_message_uses_dialog_snapshot(self):
        top = types.Message(id=41, peer_id=types.PeerChannel(5),
                            date=datetime.now(timezone.utc), message='https://t.me/+FromDialog')
        source = SimpleNamespace(message=top, input_entity='source')
        client = FakeClient()
        messages = [message async for message in invite_inbox.new_source_messages(client, source, 40)]
        self.assertEqual(messages, [top])
        self.assertEqual(client.history_reads, 0)

    async def test_unpriced_member_preview_does_not_consume_invite(self):
        message = telegram_message(301, 'https://t.me/+UnknownPrice')
        member = FakeClient(invite_previews={
            'UnknownPrice': types.ChatInviteAlready(chat=types.ChatEmpty(id=100)),
        })
        self.assertTrue(await self.deliver(member, 'user1:7', message))
        self.assertEqual(member.requests, [])
        nonmember = FakeClient()
        self.assertTrue(await self.deliver(nonmember, 'user2:8', message))
        self.assertEqual(len(nonmember.requests), 1)

    async def test_paused_account_cannot_deliver(self):
        self.inbox.account_active = lambda account: account != 'user1'
        client = FakeClient()
        self.assertFalse(await self.deliver(client, 'user1:7', telegram_message(302, 'https://t.me/+Paused')))
        self.assertEqual(client.checked_invites, [])
        self.assertEqual(client.requests, [])

    async def test_expired_reservation_allows_another_account_to_copy(self):
        message = telegram_message(303, 'https://t.me/+OldReservation')
        with self.assertRaises(OSError):
            await self.deliver(FakeClient(send_error=OSError('offline')), 'user1:7', message)
        with self.state.db:
            self.state.db.execute('UPDATE pending_started SET created_at=?', (time.time() - PENDING_TTL - 1,))
        client = FakeClient()
        self.assertTrue(await self.deliver(client, 'user2:8', message))
        self.assertEqual(len(client.requests), 1)

    async def test_destination_rejecting_photo_gets_text_in_general_topic(self):
        self.inbox.topic = 1
        client = FakeClient(forward_error=ChatSendPhotosForbiddenError(request=None))
        message = telegram_message(304, 'Caption with https://t.me/+PhotoInvite')
        self.assertTrue(await self.deliver(client, 'user1:7', message))
        self.assertEqual(len(client.requests), 2)
        self.assertIsInstance(client.requests[1], functions.messages.SendMessageRequest)
        self.assertEqual(client.requests[1].message, message.raw_text)
        self.assertIsNone(client.requests[1].reply_to)

    async def test_oversized_protected_copy_batches_links(self):
        message = telegram_message(305, 'Caption')
        message.noforwards = True
        message.entities = [SimpleNamespace(url=f'https://t.me/+{i:03d}' + 'A' * 40) for i in range(100)]
        client = FakeClient()
        self.assertTrue(await self.deliver(client, 'user1:7', message))
        self.assertGreater(len(client.requests), 1)
        saved = set()
        for request in client.requests:
            self.assertLessEqual(len(request.message.encode('utf-16-le')) // 2, 4096)
            saved.update(invite_keys(telegram_message(1, request.message)))
        self.assertEqual(saved, invite_keys(message))

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = InboxState(Path(directory.name) / "invites.sqlite3")
        self.addCleanup(self.state.db.close)
        self.destination = types.InputPeerChat(chat_id=456)
        self.inbox = InviteInbox(self.state, destination=-456)
        self.source = SimpleNamespace(
            id=-123, input_entity=types.InputPeerChat(chat_id=123), entity=SimpleNamespace()
        )

    async def deliver(self, client, owner, message):
        return await self.inbox.deliver(
            client, owner, self.source, self.destination, message, invite_keys(message)
        )

    async def test_same_invite_seen_by_two_accounts_is_forwarded_once(self):
        first_client = FakeClient()
        second_client = FakeClient()
        first_message = telegram_message(501, "See https://t.me/+DuplicateExample")
        second_message = telegram_message(601, "See tg://join?invite=DuplicateExample")

        handled = await asyncio.gather(
            self.deliver(first_client, "first", first_message),
            self.deliver(second_client, "second", second_message),
        )

        self.assertEqual(handled, [True, True])
        requests = first_client.requests + second_client.requests
        self.assertEqual(len(requests), 1)
        self.assertIsInstance(requests[0], functions.messages.ForwardMessagesRequest)
        self.assertEqual(first_client.history_reads + second_client.history_reads, 1)
        self.assertEqual(self.state.copied, 1)

    async def test_poll_only_redirects_to_the_joined_supergroup_named_by_telegram(self):
        old = types.Chat(
            id=456, title='Invites', photo=types.ChatPhotoEmpty(), participants_count=3,
            date=None, version=1, migrated_to=types.InputChannel(789, 1),
        )
        replacement = SimpleNamespace(
            id=-1000000000789, is_channel=True, is_group=True,
            entity=types.Channel(id=789, title='Invites', photo=types.ChatPhotoEmpty(),
                                 date=None, megagroup=True),
        )

        class MigrationClient(FakeClient):
            async def get_dialogs(self, *, ignore_migrated):
                return [replacement]

            async def __call__(self, request):
                self.requests.append(request)
                return types.messages.Chats([old])

        client = MigrationClient()
        result = await self.inbox.poll(client, 'user1', 'user1:7')
        self.assertEqual(result, invite_inbox.DestinationMigration(replacement.id))

        old.migrated_to = types.InputChannel(790, 1)
        result = await self.inbox.poll(client, 'user1', 'user1:7')
        self.assertEqual(result, 'Join the destination chat')

        old.migrated_to = types.InputChannel(789, 1)
        replacement.entity.left = True
        result = await self.inbox.poll(client, 'user1', 'user1:7')
        self.assertEqual(result, 'Join the destination chat')

        self.assertEqual(len(client.requests), 3)
        for request in client.requests:
            self.assertIsInstance(request, functions.messages.GetChatsRequest)
            self.assertEqual(request.id, [456])

    async def test_worker_reopens_saved_progress_at_the_upgraded_destination(self):
        class EndOfTest(Exception):
            pass

        replacement = -1000000000789
        polled = []

        async def poll(inbox, account, master, accounts, retry_at, cooldown_path):
            polled.append(inbox.destination)
            if inbox.destination == -456:
                inbox.state.advance('user1:7', -123, 42)
                return invite_inbox.DestinationMigration(replacement)
            self.assertEqual(inbox.state.cursor('user1:7', -123), 42)
            return 'Watching joined groups and channels'

        async def stop(seconds):
            raise EndOfTest

        with TemporaryDirectory() as directory:
            root = Path(directory)
            config = {'enabled': True, 'destination': -456}
            atomic_json(root / invite_inbox.CONFIG_FILE, config)
            atomic_json(root / 'tgcf.config.json', {})
            atomic_json(root / 'tgcf.accounts.json', {})
            with patch.object(invite_inbox, '_poll_account', poll), patch.object(invite_inbox.asyncio, 'sleep', stop), patch.object(invite_inbox, 'ACCOUNT_START_GAP_SECONDS', 0):
                with self.assertRaises(EndOfTest):
                    await invite_inbox.run(root)
            self.assertEqual(read_json(root / invite_inbox.CONFIG_FILE), {**config, 'destination': replacement})
            self.assertEqual(invite_inbox.read_status(root)['state'], 'watching')

        self.assertEqual(polled, [-456] * len(invite_inbox.ACCOUNTS) + [replacement] * len(invite_inbox.ACCOUNTS))

    async def test_poll_scans_more_than_fifty_messages_through_the_dialog_snapshot(self):
        source = self.source
        source.is_channel = False
        source.is_group = True
        dest = SimpleNamespace(
            id=-456, input_entity=self.destination, entity=SimpleNamespace(),
            is_channel=False, is_group=True,
        )
        history = [telegram_message(message_id, "Chat message") for message_id in range(1, 64)]
        for message_id in (2, 62, 63):
            history[message_id - 1].raw_text = f"https://t.me/+Invite{message_id}"
        source.message = history[61]

        class HistoryClient(FakeClient):
            async def get_dialogs(self, *, ignore_migrated):
                return [source, dest]

            async def get_permissions(self, entity, user):
                return SimpleNamespace(participant=None, is_admin=True)

            async def iter_messages(self, destination, *, min_id, reverse, limit=None, wait_time=None):
                assert reverse
                if destination == source.input_entity:
                    messages = [message for message in history if message.id > min_id]
                    for message in messages[:limit]:
                        yield message

        client = HistoryClient()
        self.state.advance("account", source.id, 1)
        await self.inbox.poll(client, "account", "account")
        self.assertEqual([request.id for request in client.requests], [[2], [62]])
        self.assertEqual(self.state.cursor("account", source.id), 62)

    async def test_existing_destination_invite_is_indexed_before_forwarding(self):
        existing = telegram_message(200, "https://t.me/joinchat/ExistingExample")
        client = FakeClient(history=[existing])
        message = telegram_message(501, "https://t.me/+ExistingExample")

        self.assertTrue(await self.deliver(client, "account", message))

        self.assertEqual(client.requests, [])
        self.assertEqual(self.state.unseen({"chat:ExistingExample"}), set())
        self.assertEqual(self.state.copied, 0)

    async def test_partial_overlap_posts_only_the_new_invite(self):
        existing = telegram_message(200, "https://t.me/+ExistingExample")
        client = FakeClient(history=[existing])
        message = telegram_message(501, "https://t.me/+ExistingExample https://t.me/+NewExample")

        self.assertTrue(await self.deliver(client, "account", message))

        self.assertEqual(len(client.requests), 1)
        request = client.requests[0]
        self.assertIsInstance(request, functions.messages.SendMessageRequest)
        self.assertEqual(invite_keys(SimpleNamespace(message=request.message)), {"chat:NewExample"})
        self.assertEqual(self.state.unseen({"chat:ExistingExample", "chat:NewExample"}), set())

    async def test_button_only_invite_is_sent_as_a_visible_link(self):
        client = FakeClient()
        message = telegram_message(501, "See the button below")
        message.reply_markup = SimpleNamespace(rows=[SimpleNamespace(buttons=[
            SimpleNamespace(url="https://t.me/+ButtonExample")
        ])])

        self.assertTrue(await self.deliver(client, "account", message))

        self.assertEqual(len(client.requests), 1)
        request = client.requests[0]
        self.assertIsInstance(request, functions.messages.SendMessageRequest)
        self.assertIn("https://t.me/+ButtonExample", request.message)

    async def test_protected_channel_copies_caption_and_supplies_hidden_invites(self):
        self.source.entity.noforwards = True
        client = FakeClient()
        caption = "Details about the event\nJoin at https://t.me/+VisibleExample"
        message = SimpleNamespace(id=501, message=caption)
        message.entities = [SimpleNamespace(url="https://t.me/+HiddenExample")]
        message.reply_markup = SimpleNamespace(rows=[SimpleNamespace(buttons=[
            SimpleNamespace(url="https://t.me/+ButtonExample")
        ])])

        self.assertTrue(await self.deliver(client, "first", message))
        self.assertTrue(await self.deliver(FakeClient(), "second", message))

        self.assertEqual(len(client.requests), 1)
        request = client.requests[0]
        self.assertIsInstance(request, functions.messages.SendMessageRequest)
        self.assertTrue(request.message.startswith(caption))
        self.assertEqual(request.message.count("https://t.me/+VisibleExample"), 1)
        self.assertEqual(invite_keys(SimpleNamespace(message=request.message)), invite_keys(message))
        self.assertEqual(self.state.copied, 1)

    async def test_protected_message_with_paid_and_seen_invites_only_posts_new_free_link(self):
        existing = telegram_message(200, "https://t.me/+ExistingExample")
        paid = invite_preview(types.StarsSubscriptionPricing(period=2592000, amount=100))
        client = FakeClient(history=[existing], invite_previews={"PaidExample": paid})
        message = telegram_message(
            501, "https://t.me/+ExistingExample https://t.me/+PaidExample https://t.me/+FreeExample"
        )
        message.noforwards = True

        self.assertTrue(await self.deliver(client, "account", message))

        self.assertEqual(len(client.requests), 1)
        request = client.requests[0]
        self.assertIsInstance(request, functions.messages.SendMessageRequest)
        self.assertEqual(invite_keys(SimpleNamespace(message=request.message)), {"chat:FreeExample"})

    async def test_forward_restriction_from_telegram_falls_back_to_copy(self):
        client = FakeClient(forward_error=ChatForwardsRestrictedError(request=None))
        message = telegram_message(501, "Read these details and join https://t.me/+FallbackExample")

        self.assertTrue(await self.deliver(client, "account", message))

        self.assertEqual(len(client.requests), 2)
        forward, copied = client.requests
        self.assertIsInstance(forward, functions.messages.ForwardMessagesRequest)
        self.assertIsInstance(copied, functions.messages.SendMessageRequest)
        self.assertEqual(copied.message, message.raw_text)
        self.assertEqual(self.state.copied, 1)

    async def test_failed_fallback_resumes_text_send_with_same_random_id(self):
        client = FakeClient(
            send_error=OSError("interrupted"), forward_error=ChatForwardsRestrictedError(request=None),
        )
        message = telegram_message(501, "Read these details and join https://t.me/+FallbackRetry")

        with self.assertRaises(OSError):
            await self.deliver(client, "account", message)
        self.assertEqual(len(client.requests), 2)
        first_copy = client.requests[-1]
        self.assertIsInstance(first_copy, functions.messages.SendMessageRequest)
        self.assertEqual(self.state.copied, 0)

        self.inbox = InviteInbox(self.state, destination=-456)
        retry = FakeClient(forward_error=ChatForwardsRestrictedError(request=None))
        self.assertTrue(await self.deliver(retry, "account", message))

        self.assertEqual(len(retry.requests), 1)
        second_copy = retry.requests[0]
        self.assertIsInstance(second_copy, functions.messages.SendMessageRequest)
        self.assertEqual(second_copy.random_id, first_copy.random_id)
        self.assertEqual(second_copy.message, first_copy.message)
        self.assertEqual(self.state.copied, 1)

    async def test_message_with_invoice_or_buy_button_is_skipped(self):
        invoice = telegram_message(501, "https://t.me/+InvoiceExample")
        invoice.media = types.MessageMediaInvoice(
            title="Subscribe", description="Recurring access", currency="XTR",
            total_amount=100, start_param="",
        )
        invoice.noforwards = True
        button = telegram_message(502, "https://t.me/+BuyButtonExample")
        button.reply_markup = types.ReplyInlineMarkup(rows=[types.KeyboardButtonRow(
            buttons=[types.KeyboardButtonBuy(text="Subscribe")],
        )])
        client = FakeClient()
        for message in (invoice, button):
            with self.subTest(message_id=message.id):
                self.assertTrue(await self.deliver(client, "account", message))
        self.assertEqual(client.requests, [])
        self.assertEqual(self.state.copied, 0)

    async def test_paid_invite_is_skipped_using_telegram_pricing(self):
        paid = invite_preview(types.StarsSubscriptionPricing(period=2592000, amount=100))
        client = FakeClient(invite_previews={"PaidExample": paid})
        message = telegram_message(501, "https://t.me/+PaidExample")
        self.assertTrue(await self.deliver(client, "account", message))
        self.assertEqual(client.checked_invites, ["PaidExample"])
        self.assertEqual(client.requests, [])
        self.assertEqual(self.state.copied, 0)

    async def test_message_with_paid_and_free_invites_posts_only_free_link(self):
        paid = invite_preview(types.StarsSubscriptionPricing(period=2592000, amount=100))
        client = FakeClient(invite_previews={"PaidExample": paid})
        message = telegram_message(501, "https://t.me/+PaidExample https://t.me/+FreeExample")
        self.assertTrue(await self.deliver(client, "account", message))
        self.assertCountEqual(client.checked_invites, ["PaidExample", "FreeExample"])
        self.assertEqual(len(client.requests), 1)
        request = client.requests[0]
        self.assertIsInstance(request, functions.messages.SendMessageRequest)
        self.assertEqual(invite_keys(SimpleNamespace(message=request.message)), {"chat:FreeExample"})

    async def test_subscribe_text_alone_does_not_exclude_a_free_invite(self):
        client = FakeClient()
        message = telegram_message(501, "Subscribe for updates for free https://t.me/+FreeExample")
        self.assertTrue(await self.deliver(client, "account", message))
        self.assertEqual(len(client.requests), 1)
        self.assertIsInstance(client.requests[0], functions.messages.ForwardMessagesRequest)

    async def test_failed_send_leaves_pending_invite_and_reuses_random_id(self):
        first_client = FakeClient(send_error=OSError("interrupted"))
        second_client = FakeClient()
        message = telegram_message(501, "https://t.me/+RetryExample")
        keys = invite_keys(message)

        with self.assertRaises(OSError):
            await self.deliver(first_client, "first", message)
        self.assertEqual(self.state.unseen(keys), keys)
        self.assertFalse(await self.deliver(second_client, "second", message))
        self.assertEqual(second_client.requests, [])

        first_client.send_error = None
        self.assertTrue(await self.deliver(first_client, "first", message))
        self.assertEqual(first_client.requests[0].random_id, first_client.requests[1].random_id)
        self.assertEqual(self.state.unseen(keys), set())
