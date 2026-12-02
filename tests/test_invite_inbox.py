"""Verify invite deduplication and forwarding without Telegram access."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from telethon.tl import functions, types

from tgcf.invite_inbox import InboxState, InviteInbox
from tgcf.invite_links import invite_keys


class FakeClient:
    def __init__(self, history=(), send_error=None, invite_previews=None):
        self.history = history
        self.requests = []
        self.checked_invites = []
        self.send_error = send_error
        self.invite_previews = invite_previews or {}

    async def iter_messages(self, destination, *, min_id, reverse):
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
        if self.send_error:
            raise self.send_error


def invite_preview(pricing=None):
    return types.ChatInvite(
        title="Example channel", photo=types.PhotoEmpty(id=0), participants_count=0, color=0,
        subscription_pricing=pricing,
    )


def telegram_message(message_id, text):
    return SimpleNamespace(id=message_id, raw_text=text)


class InviteInboxTests(unittest.IsolatedAsyncioTestCase):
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
        self.assertEqual(self.state.copied, 1)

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

    async def test_message_with_invoice_or_buy_button_is_skipped(self):
        invoice = telegram_message(501, "https://t.me/+InvoiceExample")
        invoice.media = types.MessageMediaInvoice(
            title="Subscribe", description="Recurring access", currency="XTR",
            total_amount=100, start_param="",
        )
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
