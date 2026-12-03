"""The module responsible for operating tgcf in live mode."""

import asyncio
import logging
import sys
import time
from typing import Union
from weakref import WeakValueDictionary

from telethon import TelegramClient, events, functions, types
from telethon.tl.custom.message import Message

from tgcf.activity import activity
from tgcf.past import send_message_flood_safe
from tgcf import config, const
from tgcf import storage as st
from tgcf.bot import get_events
from tgcf.config import CONFIG, get_SESSION
from tgcf.plugins import apply_plugins
from tgcf.utils import clean_session_files


_event_locks = WeakValueDictionary()


def _lock_for_event(event_uid):
    lock = _event_locks.get(event_uid)
    if lock is None:
        lock = _event_locks[event_uid] = asyncio.Lock()
    return lock


def _remember(event_uid):
    copies = st.stored.setdefault(event_uid, {})
    while len(st.stored) > const.KEEP_LAST_MANY:
        oldest = next((key for key in st.stored if key not in _event_locks), None)
        if oldest is None:
            break
        del st.stored[oldest]
    return copies


async def new_message_handler(event: Union[Message, events.NewMessage]) -> None:
    """Process new incoming messages."""
    chat_id = event.chat_id
    if chat_id not in config.from_to:
        return

    logging.info("New message received in %s", chat_id)
    message = event.message
    event_uid = st.EventUid(event)
    async with _lock_for_event(event_uid):
        tm = await apply_plugins(message)
        if not tm:
            return

        copies = _remember(event_uid)
        reply_copies = {}
        if event.is_reply:
            reply_uid = st.EventUid(st.DummyEvent(chat_id, event.reply_to_msg_id))
            reply_copies = st.stored.get(reply_uid, {})
        connection_id = next((f.connection_id for f in CONFIG.forwards if str(f.source) == str(chat_id)), None)
        try:
            for dest in config.from_to.get(chat_id, ()):
                if dest not in copies:
                    tm.reply_to = reply_copies.get(dest)
                    copies[dest] = await send_message_flood_safe(dest, tm, connection_id)
        finally:
            tm.clear()
        if connection_id:
            activity(connection_id, state='running', last_message_id=message.id, last_event=time.time(), detail='LIVE message copied', flood_until=0)


async def edited_message_handler(event) -> None:
    """Update existing copies or retain the first copy made on an edit."""
    message = event.message
    chat_id = event.chat_id
    if chat_id not in config.from_to:
        return

    logging.info("Message edited in %s", chat_id)
    event_uid = st.EventUid(event)
    async with _lock_for_event(event_uid):
        tm = await apply_plugins(message)
        if not tm:
            return

        copies = _remember(event_uid)
        marker = config.CONFIG.live.delete_on_edit
        try:
            if config.CONFIG.live.delete_sync and marker and marker == message.text:
                for dest in config.from_to.get(chat_id, ()):
                    if dest in copies:
                        await copies[dest].delete()
                        del copies[dest]
                return

            for dest in config.from_to.get(chat_id, ()):
                if dest in copies:
                    await copies[dest].edit(tm.text)
                else:
                    copies[dest] = await send_message_flood_safe(dest, tm)
        finally:
            tm.clear()


async def deleted_message_handler(event):
    """Apply source deletion events only to destination copies."""
    chat_id = event.chat_id
    if not config.CONFIG.live.delete_sync or chat_id not in config.from_to:
        return

    logging.info("Message deleted in %s", chat_id)
    for message_id in event.deleted_ids:
        event_uid = st.EventUid(st.DummyEvent(chat_id, message_id))
        async with _lock_for_event(event_uid):
            copies = st.stored.get(event_uid, {})
            for dest in config.from_to.get(chat_id, ()):
                if dest in copies:
                    await copies[dest].delete()
                    del copies[dest]


ALL_EVENTS = {
    "new": (new_message_handler, events.NewMessage()),
    "edited": (edited_message_handler, events.MessageEdited()),
    "deleted": (deleted_message_handler, events.MessageDeleted()),
}


async def start_sync() -> None:
    """Start tgcf live sync."""
    # clear past session files
    clean_session_files()

    SESSION = get_SESSION()
    client = TelegramClient(
        SESSION,
        CONFIG.login.API_ID,
        CONFIG.login.API_HASH,
        sequential_updates=CONFIG.live.sequential_updates,
    )
    if CONFIG.login.user_type == 0:
        if CONFIG.login.BOT_TOKEN == "":
            logging.warning("Bot token not found, but login type is set to bot.")
            sys.exit()
        await client.start(bot_token=CONFIG.login.BOT_TOKEN)
    else:
        await client.start()
    config.is_bot = await client.is_bot()
    logging.info(f"config.is_bot={config.is_bot}")
    command_events = get_events()

    await config.load_admins(client)

    ALL_EVENTS.update(command_events)

    for key, val in ALL_EVENTS.items():
        if config.CONFIG.live.delete_sync is False and key == "deleted":
            continue
        client.add_event_handler(*val)
        logging.info(f"Added event handler for {key}")

    if config.is_bot and const.REGISTER_COMMANDS:
        await client(
            functions.bots.SetBotCommandsRequest(
                scope=types.BotCommandScopeDefault(),
                lang_code="en",
                commands=[
                    types.BotCommand(command=key, description=value)
                    for key, value in const.COMMANDS.items()
                ],
            )
        )
    config.from_to = await config.load_from_to(client, config.CONFIG.forwards, merge_sources=True)
    await client.run_until_disconnected()
