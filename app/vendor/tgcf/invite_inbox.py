"""Collect newly posted invite links from Telegram groups and channels."""
import asyncio
import fcntl
import json
import logging
import secrets
import sqlite3
import time
from contextlib import suppress
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path

from telethon import TelegramClient, utils
from telethon.errors import (
    ChannelPrivateError, ChatForwardsRestrictedError, ChatIdInvalidError, ChatSendGifsForbiddenError,
    ChatSendMediaForbiddenError, ChatSendPhotosForbiddenError, ChatSendVideosForbiddenError,
    ChatSendVoicesForbiddenError, FloodPremiumWaitError, FloodWaitError, SlowModeWaitError,
    InviteHashEmptyError, InviteHashExpiredError, InviteHashInvalidError, MessageIdInvalidError,
    RandomIdDuplicateError, RPCError,
)
from telethon.sessions import StringSession
from telethon.tl import functions, types

from tgcf.invite_links import has_invoice_link, invite_keys, invite_link_batch, invite_text_copy
from tgcf.invite_migration import CONFIG_FILE, STATE_DIRECTORY, migrate_invite_destination
from tgcf.state_store import atomic_json, read_json
from tgcf.web_ui.telegram_tools import account_login

STATUS_FILE = '.tgcf_invite_inbox_status.json'
PAUSE_FILE = '.tgcf_paused_users.json'
PAUSE_STATE_FILE = '.tgcf_invite_inbox_pause.json'
PAUSE_SECONDS = 48 * 60 * 60
POLL_SECONDS = 6 * 60 * 60
CONFIG_REFRESH_SECONDS = 5
RPC_TIMEOUT = 45
REQUEST_GAP_SECONDS = 10
ACCOUNT_START_GAP_SECONDS = 2 * 60
PENDING_TTL = 12 * 60 * 60
RATE_LIMITED = 'Waiting for Telegram rate limit'
SCAN_INTERRUPTED = 'Check interrupted'
ACCOUNTS = ('user1', 'user2', 'user3')
RATE_WAIT_ERRORS = (FloodWaitError, FloodPremiumWaitError, SlowModeWaitError)
FORWARD_FALLBACK_ERRORS = (
    ChatForwardsRestrictedError, ChatSendGifsForbiddenError, ChatSendMediaForbiddenError,
    ChatSendPhotosForbiddenError, ChatSendVideosForbiddenError, ChatSendVoicesForbiddenError,
)


class DeliveryMode(IntEnum):
    # Values 0 and 1 retain the meaning of the existing pending.partial field.
    FORWARD = 0
    LINKS = 1
    TEXT_COPY = 2


class InviteScanInterrupted(Exception):
    """The scan can no longer make Telegram requests."""


@dataclass(frozen=True)
class DestinationMigration:
    destination: int


class PacedInviteClient(TelegramClient):
    """Space RPCs across dialogs and history pages on the same client."""

    def __init__(self, *args, active=lambda: True, **kwargs):
        super().__init__(*args, **kwargs)
        self.active = active
        self.next_request = 0
        self.pacing_lock = asyncio.Lock()

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        async with self.pacing_lock:
            delay = self.next_request - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            if not self.active():
                raise InviteScanInterrupted
            self.next_request = time.monotonic() + REQUEST_GAP_SECONDS
        return await super().__call__(request, ordered=ordered, flood_sleep_threshold=flood_sleep_threshold)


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
            CREATE TABLE IF NOT EXISTS pending_started (
                owner TEXT, peer INTEGER, message_id INTEGER, random_id INTEGER NOT NULL,
                created_at REAL NOT NULL, PRIMARY KEY (owner, peer, message_id)
            );
            CREATE TABLE IF NOT EXISTS meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                copied INTEGER NOT NULL
            );
            INSERT OR IGNORE INTO meta VALUES (1, 0);
        """)
        with self.db:
            self.db.execute('''
                INSERT OR REPLACE INTO pending_started
                SELECT p.owner, p.peer, p.message_id, p.random_id, ? FROM pending p
                LEFT JOIN pending_started s USING (owner, peer, message_id)
                WHERE s.random_id IS NULL OR s.random_id != p.random_id
            ''', (time.time(),))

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

    def operation(self, owner, peer, message_id, keys, mode):
        identity = (owner, peer, message_id)
        now = time.time()
        reservations = self.db.execute(
            'SELECT p.owner, p.peer, p.message_id, p.random_id, p.keys, p.partial, s.created_at '
            'FROM pending p JOIN pending_started s USING (owner, peer, message_id)'
        ).fetchall()
        for row in reservations:
            pending_keys = set(json.loads(row[4]))
            if row[:3] == identity:
                pending_mode = DeliveryMode(row[5])
                # A server-side restriction can be known only from the first
                # forward rejection. Retry the persisted text copy directly.
                if pending_keys == keys and (pending_mode == mode or (
                    pending_mode == DeliveryMode.TEXT_COPY and mode == DeliveryMode.FORWARD
                )):
                    return row[3], pending_mode
                # The destination history was reconciled before the retry.
                # Rebuild a request whose contents changed after filtering.
                self.complete(*identity)
                continue
            if keys & self.unseen(pending_keys):
                if now - row[6] < PENDING_TTL:
                    return None
                # The destination was checked before delivery. Let another copy
                # take over if the original send has been unresolved for 12 hours.
                self.complete(*row[:3])
        random_id = secrets.randbits(63) or 1
        with self.db:
            self.db.execute(
                "INSERT INTO pending VALUES (?, ?, ?, ?, ?, ?)",
                (*identity, random_id, json.dumps(sorted(keys)), mode),
            )
            self.db.execute('INSERT OR REPLACE INTO pending_started VALUES (?, ?, ?, ?, ?)', (*identity, random_id, now))
        return random_id, mode

    def complete(self, owner, peer, message_id, keys=(), *, sent=False):
        with self.db:
            self._record_links(keys)
            if sent:
                self.db.execute("UPDATE meta SET copied=copied+1")
            self.db.execute(
                "DELETE FROM pending WHERE owner=? AND peer=? AND message_id=?",
                (owner, peer, message_id),
            )
            self.db.execute(
                "DELETE FROM pending_started WHERE owner=? AND peer=? AND message_id=?",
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


async def _migrated_destination(client, destination, sources):
    old_id, peer_type = utils.resolve_id(destination)
    if peer_type is not types.PeerChat:
        return None
    try:
        result = await asyncio.wait_for(client(functions.messages.GetChatsRequest([old_id])), RPC_TIMEOUT)
    except ChatIdInvalidError:
        return None
    old_group = next((chat for chat in result.chats if isinstance(chat, types.Chat) and chat.id == old_id), None)
    migrated_to = getattr(old_group, 'migrated_to', None)
    if not getattr(migrated_to, 'channel_id', None):
        return None
    replacement = utils.get_peer_id(types.PeerChannel(migrated_to.channel_id))
    if any(d.id == replacement and isinstance(d.entity, types.Channel) and d.entity.megagroup for d in sources):
        return replacement
    return None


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
        preview = await asyncio.wait_for(
            client(functions.messages.CheckChatInviteRequest(key.removeprefix('chat:'))), RPC_TIMEOUT
        )
    except (ChannelPrivateError, InviteHashEmptyError, InviteHashExpiredError, InviteHashInvalidError):
        return None
    if not isinstance(preview, types.ChatInvite):
        # Already-joined and peek results lack link-specific pricing.
        return None
    return (getattr(preview, 'subscription_pricing', None) is not None
            or getattr(preview, 'subscription_form_id', None) is not None)


async def checked_history(client, destination, **kwargs):
    messages = aiter(client.iter_messages(destination, **kwargs))
    while True:
        try:
            yield await asyncio.wait_for(anext(messages), RPC_TIMEOUT)
        except StopAsyncIteration:
            return


async def new_source_messages(client, source, offset):
    # A complete dialog message at the next ID is the entire unread range.
    top = source.message
    if isinstance(top, types.Message) and top.id == offset + 1:
        yield top
        return
    async for message in checked_history(client, source.input_entity, min_id=offset, reverse=True, wait_time=1):
        yield message


class InviteInbox:
    def __init__(self, state, destination, topic=None, active=lambda: True,
                 account_active=lambda account: True):
        self.state = state
        self.destination = destination
        self.topic = topic
        self.active = active
        self.account_active = account_active
        self.delivery_lock = asyncio.Lock()

    def can_send(self, owner):
        return self.active() and self.account_active(owner.split(':', 1)[0])

    async def index_destination(self, client, owner, destination):
        # IDs in basic groups can differ between accounts. Use a separate
        # destination history cursor for each account and share the invite keys.
        index_owner = f'destination:{owner}'
        offset = self.state.cursor(index_owner, self.destination) or 0
        async for message in checked_history(
            client, destination, min_id=offset, reverse=True
        ):
            keys = invite_keys(message) if in_topic(message, self.topic) else ()
            self.state.index(index_owner, self.destination, keys, message.id)

    async def deliver(self, client, owner, source, destination, message, keys):
        async with self.delivery_lock:
            if not self.can_send(owner):
                return False
            identity = owner, source.id, message.id
            if payment_post(message) or not self.state.unseen(keys):
                self.state.complete(*identity)
                return True
            await self.index_destination(client, owner, destination)
            if not self.can_send(owner):
                return False
            new = self.state.unseen(keys)
            for key in sorted(new):
                paid = await chat_requires_payment(client, key)
                if paid is True:
                    self.state.exclude_paid(key)
                if paid is not False:
                    new.remove(key)
            if not self.can_send(owner):
                return False
            if not new:
                self.state.complete(*identity)
                return True
            if keys - new:
                mode = DeliveryMode.LINKS
            elif getattr(source.entity, 'noforwards', False) or getattr(message, 'noforwards', False):
                mode = DeliveryMode.TEXT_COPY
            elif new - invite_keys(message, include_buttons=False):
                # Telegram may strip URL buttons on a native forward.
                mode = DeliveryMode.LINKS
            else:
                mode = DeliveryMode.FORWARD

            reply_topic = self.topic if self.topic not in (None, 1) else None
            while new and self.can_send(owner):
                outgoing_keys = new
                body = None
                if mode == DeliveryMode.TEXT_COPY:
                    body = invite_text_copy(message, new)
                    if body is None:
                        mode = DeliveryMode.LINKS
                if mode == DeliveryMode.LINKS:
                    body, outgoing_keys = invite_link_batch(new)
                    if not outgoing_keys:
                        self.state.complete(*identity)
                        return True
                op = self.state.operation(*identity, outgoing_keys, mode)
                if op is None:
                    # The same invite has an unresolved send from another source.
                    return False
                random_id, mode = op
                if mode == DeliveryMode.FORWARD:
                    request = functions.messages.ForwardMessagesRequest(
                        from_peer=source.input_entity, id=[message.id], to_peer=destination,
                        random_id=[random_id], top_msg_id=reply_topic,
                    )
                else:
                    # The reservation may select a text copy after a server
                    # rejected a forward on an earlier run.
                    if body is None:
                        body = invite_text_copy(message, outgoing_keys)
                        if body is None:
                            mode = DeliveryMode.LINKS
                            continue
                    request = functions.messages.SendMessageRequest(
                        peer=destination, message=body, random_id=random_id, no_webpage=True,
                        reply_to=types.InputReplyToMessage(reply_topic) if reply_topic else None,
                    )
                try:
                    await asyncio.wait_for(client(request), RPC_TIMEOUT)
                except RandomIdDuplicateError:
                    # Telegram already accepted a request with this operation ID.
                    pass
                except FORWARD_FALLBACK_ERRORS:
                    if mode != DeliveryMode.FORWARD:
                        raise
                    mode = DeliveryMode.TEXT_COPY
                    continue
                except MessageIdInvalidError:
                    if mode != DeliveryMode.FORWARD:
                        raise
                    self.state.complete(*identity)
                    return True
                self.state.complete(*identity, outgoing_keys, sent=True)
                new -= outgoing_keys
                mode = DeliveryMode.LINKS
            return not new

    async def poll(self, client, account, owner):
        dialogs = await asyncio.wait_for(client.get_dialogs(ignore_migrated=True), RPC_TIMEOUT)
        sources = [d for d in dialogs if joined_chat(d)]
        dest = next((d for d in sources if d.id == self.destination), None)
        if dest is None:
            replacement = await _migrated_destination(client, self.destination, sources)
            if replacement is not None:
                return DestinationMigration(replacement)
            return 'Join the destination chat'
        permissions = await asyncio.wait_for(client.get_permissions(dest.entity, 'me'), RPC_TIMEOUT)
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
            result = await asyncio.wait_for(client(functions.messages.GetForumTopicsByIDRequest(
                peer=dest.input_entity, topics=[self.topic],
            )), RPC_TIMEOUT)
            if not any(isinstance(topic, types.ForumTopic) and not topic.closed
                       for topic in result.topics):
                return 'The configured destination topic is unavailable'
        indexed_to = self.state.cursor(f'destination:{owner}', self.destination)
        if indexed_to is None or dest.message is None or dest.message.id > indexed_to:
            async with self.delivery_lock:
                await self.index_destination(client, owner, dest.input_entity)
        incomplete = 0
        for source in sources:
            if not self.can_send(owner):
                break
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
                async for message in new_source_messages(client, source, offset):
                    # Process the whole backlog up to this scan's snapshot.
                    if message.id > top or not self.can_send(owner):
                        break
                    keys = invite_keys(message)
                    if source.id == self.destination and in_topic(message, self.topic):
                        keys = set()
                    if keys and not await self.deliver(client, owner, source, dest.input_entity, message, keys):
                        incomplete += 1
                        break
                    self.state.advance(owner, source.id, message.id)
            except RATE_WAIT_ERRORS:
                raise
            except (RPCError, asyncio.TimeoutError, OSError) as error:
                # Keep the cursor at the first undelivered message and let other
                # sources and accounts complete this polling round.
                logging.info('%s could not process a source: %s', account, type(error).__name__)
                incomplete += 1
        if not self.active():
            return SCAN_INTERRUPTED
        if not self.account_active(account):
            return 'Account paused'
        if incomplete:
            return f'Incomplete scan ({incomplete} sources will be retried)'
        return 'Watching joined groups and channels'


async def _poll_account(inbox, account, master, accounts, retry_at, cooldown_path):
    if not inbox.active():
        return SCAN_INTERRUPTED
    if not inbox.account_active(account):
        return 'Account paused'
    if retry_at.get(account, 0) > time.monotonic():
        return RATE_LIMITED
    client = None
    try:
        login = account_login(master, accounts, account)
        if login.get('user_type', 1) == 0 or not login.get('SESSION_STRING'):
            return 'Telegram login required'
        client = PacedInviteClient(
            StringSession(login['SESSION_STRING']), login['API_ID'], login['API_HASH'],
            request_retries=1, connection_retries=1, flood_sleep_threshold=0, timeout=15,
            receive_updates=False, raise_last_call_error=True,
            active=lambda: inbox.active() and inbox.account_active(account),
        )
        await asyncio.wait_for(client.connect(), RPC_TIMEOUT)
        me = await asyncio.wait_for(client.get_me(), RPC_TIMEOUT)
        if me is None:
            return 'Telegram login required'
        return await inbox.poll(client, account, f'{account}:{me.id}')
    except InviteScanInterrupted:
        return SCAN_INTERRUPTED if inbox.account_active(account) else 'Account paused'
    except RATE_WAIT_ERRORS as error:
        now = time.monotonic()
        retry_at[account] = now + max(1, error.seconds) + REQUEST_GAP_SECONDS
        atomic_json(cooldown_path, {
            key: time.time() + deadline - now for key, deadline in retry_at.items() if deadline > now
        })
        request = error.request
        while isinstance(request, functions.InvokeWithoutUpdatesRequest):
            request = request.query
        logging.info('%s rate delayed %s for %s seconds', account, type(request).__name__, error.seconds)
        return RATE_LIMITED
    except (OSError, ValueError, RPCError, asyncio.TimeoutError) as error:
        # Never put invite tokens, message text or session strings in logs.
        return f'Telegram check failed ({type(error).__name__})'
    finally:
        if client is not None:
            with suppress(OSError, asyncio.TimeoutError):
                await asyncio.wait_for(client.disconnect(), RPC_TIMEOUT)


def read_status(root):
    return read_json(Path(root) / STATUS_FILE, {})


def read_invite_pause_until(root, now=None):
    """Return the persisted deadline only while the timed pause is active."""
    current_time = time.time() if now is None else now
    deadline = read_json(Path(root) / PAUSE_STATE_FILE, {}).get('paused_until')
    if type(deadline) in (int, float) and current_time < deadline < float('inf'):
        return deadline
    return None


async def run(root):
    private = root / STATE_DIRECTORY
    private.mkdir(mode=0o700, exist_ok=True)
    with (private / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cooldown_path = private / 'rate_limits.json'
        now = time.time()
        retry_at = {account: time.monotonic() + deadline - now
                    for account, deadline in read_json(cooldown_path, {}).items()
                    if account in ACCOUNTS and isinstance(deadline, (float, int)) and deadline > now}
        next_runs = {}
        statuses = {}
        previous_config, previous_paused = None, {}
        reported_pause = None
        while True:
            now = time.time()
            pause_until = read_invite_pause_until(root, now)
            if pause_until is not None:
                if pause_until != reported_pause:
                    next_runs.clear()
                    statuses.clear()
                    atomic_json(root / STATUS_FILE, {
                        'state': 'paused', 'detail': 'Invite scans resume automatically.',
                        'accounts': {}, 'copied': read_status(root).get('copied', 0),
                        'paused_until': pause_until, 'next_check_at': pause_until, 'updated_at': now,
                    })
                    reported_pause = pause_until
                await asyncio.sleep(min(CONFIG_REFRESH_SECONDS, pause_until - now))
                continue
            reported_pause = None
            config = read_json(root / CONFIG_FILE, {})
            paused = read_json(root / PAUSE_FILE, {})
            if config != previous_config:
                next_runs.clear()
                statuses.clear()
            for account in ACCOUNTS:
                if bool(paused.get(account)) != bool(previous_paused.get(account)):
                    next_runs.pop(account, None)
            previous_config, previous_paused = config, paused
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
            started = time.monotonic()
            for index, account in enumerate(ACCOUNTS):
                next_runs.setdefault(account, started + index * ACCOUNT_START_GAP_SECONDS)
            due = [account for account in ACCOUNTS if next_runs[account] <= started]
            state = InboxState(private / f'{destination}-{topic or 0}.sqlite')
            try:
                inbox = InviteInbox(
                    state, destination, topic,
                    active=lambda: (read_invite_pause_until(root) is None
                                    and read_json(root / CONFIG_FILE, {}) == config),
                    account_active=lambda account: not read_json(root / PAUSE_FILE, {}).get(account),
                )
                results = await asyncio.gather(*(
                    _poll_account(inbox, account, master, accounts, retry_at, cooldown_path)
                    for account in due
                ), return_exceptions=True)
                copied = state.copied
            finally:
                state.db.close()
            if read_invite_pause_until(root) is not None:
                continue
            migrations = {result.destination for result in results if isinstance(result, DestinationMigration)}
            migration_issue = ''
            if len(migrations) == 1:
                try:
                    migrated = migrate_invite_destination(root, config, migrations.pop())
                except (OSError, sqlite3.Error, ValueError) as error:
                    logging.warning('Could not migrate invite destination (%s)', type(error).__name__)
                    migration_issue = 'Could not move invite inbox progress to the upgraded group. Check the worker logs.'
                else:
                    if migrated:
                        logging.info('Invite inbox destination upgraded to a supergroup')
                    continue
            elif migrations:
                migration_issue = 'Accounts reported different upgraded groups. Check the invite inbox destination.'
            for account, result in zip(due, results):
                if isinstance(result, DestinationMigration):
                    result = 'Destination migration needs attention'
                statuses[account] = (f'Check failed ({type(result).__name__})'
                                     if isinstance(result, Exception) else result)
                if result == RATE_LIMITED:
                    next_runs[account] = retry_at[account]
                elif result == SCAN_INTERRUPTED:
                    next_runs[account] = time.monotonic() + CONFIG_REFRESH_SECONDS
                else:
                    next_runs[account] = started + POLL_SECONDS
            next_check = min(next_runs.values())
            ready = sum(value.startswith('Watching ') for value in statuses.values())
            intentionally_paused = sum(value == 'Account paused' for value in statuses.values())
            worker_state = 'needs_attention'
            if len(statuses) < len(ACCOUNTS) and ready + intentionally_paused == len(statuses):
                worker_state = 'starting'
            if ready + intentionally_paused == len(ACCOUNTS):
                worker_state = 'watching' if ready else 'paused'
            updated_at = time.time()
            atomic_json(root / STATUS_FILE, {
                'state': worker_state,
                'detail': migration_issue or f'{ready} of {len(ACCOUNTS)} accounts watching.',
                'accounts': statuses, 'copied': copied, 'updated_at': updated_at,
                'next_check_at': updated_at + max(0, next_check - time.monotonic()),
            })
            # Notice config changes promptly without increasing Telegram polling.
            while (remaining := next_check - time.monotonic()) > 0:
                await asyncio.sleep(min(CONFIG_REFRESH_SECONDS, remaining))
                if (read_invite_pause_until(root) is not None
                        or read_json(root / CONFIG_FILE, {}) != config
                        or read_json(root / PAUSE_FILE, {}) != paused):
                    break
