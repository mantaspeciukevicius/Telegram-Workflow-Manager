"""The module for running tgcf in past mode.

- past mode can only operate with a user account.
- past mode deals with all existing messages.
"""

import asyncio
import logging
import time

from telethon import TelegramClient
from telethon.errors.rpcerrorlist import FloodWaitError
from telethon.tl.custom.message import Message
from telethon.tl.patched import MessageService

from tgcf.activity import activity
from tgcf.route_health import block, report, restriction, skip_allowed, source_link
from tgcf.backup_routes import peer_key
from tgcf import config
from tgcf import storage as st
from tgcf.config import CONFIG, get_SESSION, write_config
from tgcf.plugins import apply_plugins
from tgcf.utils import clean_session_files, send_message


async def send_message_flood_safe(dest, tm, connection_id=None):
    """Send one message and retry the SAME message after Telegram FloodWait."""
    while True:
        try:
            return await send_message(dest, tm)

        except FloodWaitError as fwe:
            wait_seconds = int(fwe.seconds) + 5

            logging.warning(
                "Telegram FloodWait while sending to %s. "
                "Waiting %s seconds, then retrying the SAME message.",
                dest,
                wait_seconds,
            )

            if connection_id:
                activity(connection_id, state='flood_wait', flood_until=time.time() + wait_seconds, detail='Telegram rate limit; retrying the same message')
            await asyncio.sleep(wait_seconds)
            if connection_id:
                activity(connection_id, state='running', flood_until=0)

            logging.info(
                "FloodWait finished. Retrying the same message to %s.",
                dest,
            )


async def forward_job() -> None:
    """Forward all existing messages in the concerned chats."""
    clean_session_files()
    if CONFIG.login.user_type != 1:
        logging.warning(
            "You cannot use bot account for tgcf past mode. Telegram does not allow bots to access chat history."
        )
        return
    SESSION = get_SESSION()
    async with TelegramClient(
        SESSION, CONFIG.login.API_ID, CONFIG.login.API_HASH
    ) as client:
        # A readable public chat is not necessarily a joined chat. Do not keep
        # retrying sources the assigned account has left.
        dialogs = await client.get_dialogs()
        joined = {peer_key(d.id) for d in dialogs if not getattr(d.entity, 'left', False)}
        usernames = {peer_key(d.entity.username) for d in dialogs
                     if getattr(d.entity, 'username', None) and not getattr(d.entity, 'left', False)}
        for forward in CONFIG.forwards:
            source = peer_key(forward.source)
            if source not in joined and source not in usernames:
                block(forward, 'source_unavailable', 'Source is not in this account’s joined chats. Rejoin, then Retry route.')
                activity(forward.connection_id, state='blocked', detail='Source not joined; automatic retries stopped')
                return
        config.from_to = await config.load_from_to(client, config.CONFIG.forwards)
        client: TelegramClient
        for from_to, forward in zip(config.from_to.items(), config.CONFIG.forwards):
            src, dest = from_to
            last_id = forward.offset
            activity(forward.connection_id, state='running', detail='Copying history', flood_until=0)
            report(forward.connection_id, state='running', reason='', blocked_message=None, detail='Copying history')
            forward: config.Forward
            logging.info(f"Forwarding messages from {src} to {dest}")
            async for message in client.iter_messages(
                src, reverse=True, offset_id=forward.offset
            ):
                message: Message
                event = st.DummyEvent(message.chat_id, message.id)
                event_uid = st.EventUid(event)

                if forward.end and message.id > forward.end:
                    break
                if isinstance(message, MessageService):
                    continue
                if not message.message and message.media is None:
                    # Telegram may expose an empty history entry. There is no
                    # content to copy, but its ID must not block later messages.
                    forward.offset = message.id
                    for current in CONFIG.forwards:
                        if current.connection_id == forward.connection_id:
                            current.offset = message.id
                            break
                    write_config(CONFIG, persist=False)
                    logging.info('Skipped empty source message with id = %s', message.id)
                    continue
                try:
                    tm = await apply_plugins(message)
                    if not tm:
                        continue
                    st.stored[event_uid] = {}

                    if message.is_reply:
                        r_event = st.DummyEvent(
                            message.chat_id, message.reply_to_msg_id
                        )
                        r_event_uid = st.EventUid(r_event)
                    skipped_unavailable = False
                    for d in dest:
                        if message.is_reply and r_event_uid in st.stored:
                            tm.reply_to = st.stored.get(r_event_uid).get(d)
                        try:
                            fwded_msg = await send_message_flood_safe(d, tm, forward.connection_id)
                        except Exception as err:
                            reason = restriction(err)
                            if not reason or not skip_allowed(forward.connection_id):
                                raise
                            skipped_unavailable = True
                            # User opted in: copy a reference, never bypass content restrictions.
                            text = '[Not copied: ' + reason.replace('_', ' ') + ']\n' + source_link(message)
                            while True:
                                try:
                                    fwded_msg = await client.send_message(d, text, parse_mode=None, link_preview=False)
                                    break
                                except FloodWaitError as wait:
                                    await asyncio.sleep(int(wait.seconds) + 5)
                            report(forward.connection_id, last_skipped_message=message.id, last_skip_reason=reason)

                        st.stored[event_uid].update({d: fwded_msg.id})
                    tm.clear()
                    last_id = message.id
                    logging.info(f"forwarding message with id = {last_id}")
                    forward.offset = last_id
                    # Saving validates/replaces CONFIG.forwards. The iterator's
                    # original Forward object is detached after the first save.
                    for current in CONFIG.forwards:
                        if current.connection_id == forward.connection_id:
                            current.offset = last_id
                            break
                    write_config(CONFIG, persist=False)
                    report(forward.connection_id, state='running', last_message_id=last_id, detail='Source link recorded; unavailable content was not copied' if skipped_unavailable else 'Message copied', **({'last_reference_at': time.time()} if skipped_unavailable else {'last_success_at': time.time()}))
                    activity(forward.connection_id, state='running', last_message_id=last_id, last_event=time.time(), detail='Message copied', flood_until=0)
                    await asyncio.sleep(CONFIG.past.delay)
                    logging.info(f"slept for {CONFIG.past.delay} seconds")

                except FloodWaitError as fwe:
                    logging.info(f"Sleeping for {fwe}")
                    await asyncio.sleep(delay=fwe.seconds)
                except Exception as err:
                    reason = restriction(err)
                    if reason:
                        block(forward, reason, str(err), message.id)
                        activity(forward.connection_id, state='blocked', detail=reason.replace('_', ' '))
                        logging.warning('Route blocked at message %s: %s; waiting for explicit recovery', message.id, reason)
                        return
                    report(forward.connection_id, state='error', detail=f'{type(err).__name__}: {err}', last_error_at=time.time())
                    activity(forward.connection_id, state='error', detail=f'{type(err).__name__}: {err}')
                    logging.error('%s: %s', type(err).__name__, err)
                    raise

            report(forward.connection_id, state='caught_up', detail='Reached end of available history', last_checked_at=time.time())
