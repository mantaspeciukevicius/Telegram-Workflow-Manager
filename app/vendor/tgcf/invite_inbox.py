"""Collect newly posted invite links from Telegram groups and channels."""
import asyncio
import fcntl
import json
import logging
import secrets
import sqlite3
import time
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import (
    ChannelPrivateError, ChatForwardsRestrictedError, FloodWaitError,
    InviteHashEmptyError, InviteHashExpiredError, InviteHashInvalidError, MessageIdInvalidError,
    RandomIdDuplicateError, RPCError,
)
from telethon.sessions import StringSession
from telethon.tl import functions, types

from tgcf.invite_links import has_invoice_link, invite_keys, invite_url
from tgcf.state_store import atomic_json, read_json
from tgcf.web_ui.telegram_tools import account_login

CONFIG_FILE = '.tgcf_invite_inbox.json'
STATUS_FILE = '.tgcf_invite_inbox_status.json'
POLL_SECONDS = 6 * 60 * 60
CONFIG_REFRESH_SECONDS = 5
ACCOUNTS = ('user1', 'user2', 'user3')


class InboxState:
    """Store progress and confirmed links separately for each destination."""

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        path.chmod(0o600)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS seen (key TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS paid_invites (key TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS cursors (
                owner TEXT, peer INTEGER, last_id INTEGER NOT NULL,
                PRIMARY KEY (owner, peer)
            );
            CREATE TABLE IF NOT EXISTS pending (
                owner TEXT, peer INTEGER, message_id INTEGER, random_id INTEGER NOT NULL,
                keys TEXT NOT NULL, partial INTEGER NOT NULL,
                PRIMARY KEY (owner, peer, message_id)
            );
            CREATE TABLE IF NOT EXISTS meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                copied INTEGER NOT NULL
            );
            INSERT OR IGNORE INTO meta VALUES (1, 0);
        """)

    def cursor(self, owner, peer):
        row = self.db.execute(
            "SELECT last_id FROM cursors WHERE owner=? AND peer=?", (owner, peer)
        ).fetchone()
        return row[0] if row else None

    def advance(self, owner, peer, last_id):
        self.db.execute("""
            INSERT INTO cursors VALUES (?, ?, ?)
            ON CONFLICT(owner, peer) DO UPDATE SET last_id=MAX(last_id, excluded.last_id)
        """, (owner, peer, last_id))
        self.db.commit()

    @property
    def copied(self):
        return self.db.execute("SELECT copied FROM meta").fetchone()[0]

    def _record_links(self, keys):
        self.db.executemany("INSERT OR IGNORE INTO seen VALUES (?)", ((key,) for key in keys))

    def index(self, owner, peer, keys, message_id):
        with self.db:
            self._record_links(keys)
            self.db.execute("""
                INSERT INTO cursors VALUES (?, ?, ?)
                ON CONFLICT(owner, peer) DO UPDATE SET last_id=MAX(last_id, excluded.last_id)
            """, (owner, peer, message_id))

    def unseen(self, keys):
        return {key for key in keys if self.db.execute(
            "SELECT 1 FROM seen WHERE key=? UNION ALL SELECT 1 FROM paid_invites WHERE key=?", (key, key)
        ).fetchone() is None}

    def exclude_paid(self, key):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO paid_invites VALUES (?)", (key,))

    def operation(self, owner, peer, message_id, keys, partial):
        identity = (owner, peer, message_id)
        for row in self.db.execute("SELECT owner, peer, message_id, random_id, keys, partial FROM pending").fetchall():
            pending_keys = set(json.loads(row[4]))
            if row[:3] == identity:
                if pending_keys == keys and bool(row[5]) == partial:
                    return row[3], pending_keys, partial
                # The destination history was reconciled before the retry.
                # Rebuild a request whose contents changed after filtering.
                self.complete(*identity)
                continue
            if keys & self.unseen(pending_keys):
                return None
        random_id = secrets.randbits(63) or 1
        with self.db:
            self.db.execute(
                "INSERT INTO pending VALUES (?, ?, ?, ?, ?, ?)",
                (*identity, random_id, json.dumps(sorted(keys)), partial),
            )
        return random_id, keys, partial

    def complete(self, owner, peer, message_id, keys=(), *, sent=False):
        with self.db:
            self._record_links(keys)
            if sent:
                self.db.execute("UPDATE meta SET copied=copied+1")
            self.db.execute(
                "DELETE FROM pending WHERE owner=? AND peer=? AND message_id=?",
                (owner, peer, message_id),
            )


def in_topic(message, topic):
    if topic is None:
        return True
    if message.id == topic:
        return True
    reply = getattr(message, 'reply_to', None)
    if topic == 1:
        return not getattr(reply, 'forum_topic', False)
    return bool(getattr(reply, 'forum_topic', False) and
                (getattr(reply, 'reply_to_top_id', None) or
                 getattr(reply, 'reply_to_msg_id', None)) == topic)


def joined_chat(dialog):
    return ((dialog.is_channel or dialog.is_group)
            and not getattr(dialog.entity, 'left', False)
            and not getattr(dialog.entity, 'deactivated', False)
            and not isinstance(dialog.entity, (types.ChatForbidden, types.ChannelForbidden)))


def payment_post(message):
    if isinstance(getattr(message, 'media', None), types.MessageMediaInvoice):
        return True
    markup = getattr(message, 'reply_markup', None)
    return any(isinstance(button, types.KeyboardButtonBuy)
               for row in (getattr(markup, 'rows', None) or ())
               for button in (getattr(row, 'buttons', None) or ())) or has_invoice_link(message)


async def chat_requires_payment(client, key):
    if not key.startswith('chat:'):
        return False
    try:
        preview = await client(functions.messages.CheckChatInviteRequest(key.removeprefix('chat:')))
    except (ChannelPrivateError, InviteHashEmptyError, InviteHashExpiredError, InviteHashInvalidError):
        # Telegram returned no link pricing. Preserve the existing archive behavior.
        return False
    return (getattr(preview, 'subscription_pricing', None) is not None
            or getattr(preview, 'subscription_form_id', None) is not None)


class InviteInbox:
    def __init__(self, state, destination, topic=None, active=lambda: True):
        self.state = state
        self.destination = destination
        self.topic = topic
        self.active = active
        self.delivery_lock = asyncio.Lock()

    async def index_destination(self, client, owner, destination):
        # IDs in basic groups can differ between accounts. Use a separate
        # destination history cursor for each account and share the invite keys.
        index_owner = f'destination:{owner}'
        offset = self.state.cursor(index_owner, self.destination) or 0
        async for message in client.iter_messages(
            destination, min_id=offset, reverse=True
        ):
            keys = invite_keys(message) if in_topic(message, self.topic) else ()
            self.state.index(index_owner, self.destination, keys, message.id)

    async def deliver(self, client, owner, source, destination, message, keys):
        async with self.delivery_lock:
            if not self.active():
                return False
            identity = owner, source.id, message.id
            if (payment_post(message) or getattr(source.entity, 'noforwards', False)
                    or getattr(message, 'noforwards', False)):
                self.state.complete(*identity)
                return True
            await self.index_destination(client, owner, destination)
            if not self.active():
                return False
            new = self.state.unseen(keys)
            for key in sorted(new):
                if await chat_requires_payment(client, key):
                    self.state.exclude_paid(key)
                    new.remove(key)
            if not self.active():
                return False
            if not new:
                self.state.complete(*identity)
                return True
            # Telegram may strip URL buttons on a native forward.
            partial = bool(keys - new or new - invite_keys(message, include_buttons=False))
            op = self.state.operation(*identity, new, partial)
            if op is None:
                # The same invite has an unresolved send from another source.
                return False
            random_id, op_keys, partial = op
            if partial:
                request = functions.messages.SendMessageRequest(
                    peer=destination,
                    message='\n'.join(invite_url(key) for key in sorted(op_keys)),
                    random_id=random_id, no_webpage=True,
                    reply_to=types.InputReplyToMessage(self.topic) if self.topic else None,
                )
            else:
                request = functions.messages.ForwardMessagesRequest(
                    from_peer=source.input_entity, id=[message.id], to_peer=destination,
                    random_id=[random_id], top_msg_id=self.topic,
                )
            try:
                await client(request)
            except RandomIdDuplicateError:
                # Telegram already accepted a request with this operation ID.
                pass
            except (ChatForwardsRestrictedError, MessageIdInvalidError):
                self.state.complete(*identity)
                return True
            self.state.complete(*identity, op_keys, sent=True)
            return True

    async def poll(self, client, account, owner):
        dialogs = await client.get_dialogs(ignore_migrated=True)
        sources = [d for d in dialogs if joined_chat(d)]
        dest = next((d for d in sources if d.id == self.destination), None)
        if dest is None:
            return 'Join the destination chat'
        permissions = await client.get_permissions(dest.entity, 'me')
        if getattr(dest.entity, 'broadcast', False):
            can_post = permissions.is_creator or (
                permissions.is_admin and getattr(permissions, 'post_messages', False)
            )
        else:
            restrictions = (getattr(permissions.participant, 'banned_rights', None),
                            getattr(dest.entity, 'default_banned_rights', None))
            can_post = permissions.is_admin or (not permissions.has_left and not any(
                getattr(rights, flag, False) for rights in restrictions
                for flag in ('view_messages', 'send_messages', 'send_plain')
            ))
        if not can_post:
            return 'Posting permission required in the destination'
        if self.topic is not None and not getattr(dest.entity, 'forum', False):
            return 'The configured destination is not a forum'
        if self.topic is not None:
            result = await client(functions.messages.GetForumTopicsByIDRequest(
                peer=dest.input_entity, topics=[self.topic],
            ))
            if not any(isinstance(topic, types.ForumTopic) and not topic.closed
                       for topic in result.topics):
                return 'The configured destination topic is unavailable'
        async with self.delivery_lock:
            await self.index_destination(client, owner, dest.input_entity)
        for source in sources:
            if not self.active():
                return 'Configuration changed'
            if source.id == self.destination and self.topic is None:
                continue
            top = source.message.id if source.message else 0
            offset = self.state.cursor(owner, source.id)
            if offset is None:
                # A new source starts with the latest message already present.
                self.state.advance(owner, source.id, top)
                continue
            if top <= offset:
                continue
            try:
                async for message in client.iter_messages(
                    source.input_entity, min_id=offset, reverse=True, wait_time=1
                ):
                    # Process the whole backlog up to this scan's snapshot.
                    if message.id > top or not self.active():
                        break
                    keys = invite_keys(message)
                    if source.id == self.destination and in_topic(message, self.topic):
                        keys = set()
                    if keys and not await self.deliver(client, owner, source, dest.input_entity, message, keys):
                        break
                    self.state.advance(owner, source.id, message.id)
            except FloodWaitError:
                raise
            except RPCError as error:
                # Keep the cursor at the first undelivered message and let other
                # sources and accounts complete this polling round.
                logging.info('%s could not process a source: %s', account, type(error).__name__)
        return 'Watching joined groups and channels'


async def _poll_account(inbox, account, master, accounts, retry_at):
    if retry_at.get(account, 0) > time.monotonic():
        return 'Waiting for Telegram rate limit'
    client = None
    try:
        login = account_login(master, accounts, account)
        if not login.get('SESSION_STRING'):
            return 'Telegram login required'
        client = TelegramClient(
            StringSession(login['SESSION_STRING']), login['API_ID'], login['API_HASH'],
            request_retries=1, connection_retries=1, flood_sleep_threshold=15, timeout=15,
            receive_updates=False,
        )
        await client.connect()
        me = await client.get_me()
        if me is None:
            return 'Telegram login required'
        return await inbox.poll(client, account, f'{account}:{me.id}')
    except FloodWaitError as error:
        retry_at[account] = time.monotonic() + error.seconds
        return 'Waiting for Telegram rate limit'
    except (OSError, ValueError, RPCError) as error:
        # Never put invite tokens, message text or session strings in logs.
        return f'Telegram check failed ({type(error).__name__})'
    finally:
        if client is not None:
            await client.disconnect()


def read_status(root):
    return read_json(Path(root) / STATUS_FILE, {})


async def run(root):
    private = root / '.tgcf_invite_inbox'
    private.mkdir(mode=0o700, exist_ok=True)
    with (private / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        retry_at = {}
        while True:
            config = read_json(root / CONFIG_FILE, {})
            destination = config.get('destination')
            topic = config.get('topic')
            if not config.get('enabled') or not destination:
                atomic_json(root / STATUS_FILE, {
                    'state': 'disabled', 'detail': 'Select an Invites destination to start.',
                    'accounts': {}, 'updated_at': time.time(),
                })
                await asyncio.sleep(10)
                continue
            if type(destination) is not int or destination >= 0 or (
                topic is not None and (type(topic) is not int or topic < 1)
            ):
                atomic_json(root / STATUS_FILE, {
                    'state': 'invalid', 'detail': 'Enter a signed group/channel ID and optional topic ID.',
                    'accounts': {}, 'updated_at': time.time(),
                })
                await asyncio.sleep(10)
                continue
            master = read_json(root / 'tgcf.config.json')
            accounts = read_json(root / 'tgcf.accounts.json')
            next_check = time.monotonic() + POLL_SECONDS
            state = InboxState(private / f'{destination}-{topic or 0}.sqlite')
            try:
                inbox = InviteInbox(state, destination, topic,
                                    active=lambda: read_json(root / CONFIG_FILE, {}) == config)
                results = await asyncio.gather(*(
                    _poll_account(inbox, account, master, accounts, retry_at)
                    for account in ACCOUNTS
                ), return_exceptions=True)
                statuses = {
                    account: (f'Check failed ({type(result).__name__})'
                              if isinstance(result, Exception) else result)
                    for account, result in zip(ACCOUNTS, results)
                }
                ready = sum(value.startswith('Watching ') for value in statuses.values())
                updated_at = time.time()
                atomic_json(root / STATUS_FILE, {
                    'state': 'watching' if ready == len(ACCOUNTS) else 'needs_attention',
                    'detail': f'{ready} of {len(ACCOUNTS)} accounts watching.',
                    'accounts': statuses, 'copied': state.copied, 'updated_at': updated_at,
                    'next_check_at': updated_at + max(0, next_check - time.monotonic()),
                })
            finally:
                state.db.close()
            # Notice config changes promptly without increasing Telegram polling.
            while (remaining := next_check - time.monotonic()) > 0:
                await asyncio.sleep(min(CONFIG_REFRESH_SECONDS, remaining))
                if read_json(root / CONFIG_FILE, {}) != config:
                    break
