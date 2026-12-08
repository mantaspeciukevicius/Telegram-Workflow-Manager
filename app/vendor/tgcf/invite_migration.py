"""Transfer invite inbox state when Telegram migrates its destination."""

import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from tgcf.state_store import atomic_json, locked, read_json


CONFIG_FILE = '.tgcf_invite_inbox.json'
STATE_DIRECTORY = '.tgcf_invite_inbox'
CHANNEL_MARK = 10**12


class InviteMigrationConflict(ValueError):
    """The replacement already has independent invite inbox state."""


def _belongs_to_migration(path, source_id, replacement_id):
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        marker = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='destination_migration'"
        ).fetchone()
        return bool(marker and db.execute(
            'SELECT 1 FROM destination_migration WHERE source=? AND replacement=?',
            (source_id, replacement_id),
        ).fetchone())


def _publish_state(source, target, source_id, replacement_id):
    # Publish a complete snapshot before updating the configuration. The marker
    # allows the same migration to retry if the configuration write is interrupted.
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix='.migrate-', suffix='.sqlite') as temp:
        with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)) as old_db:
            with closing(sqlite3.connect(temp.name)) as new_db:
                old_db.backup(new_db)
                new_db.execute('PRAGMA journal_mode=DELETE').fetchone()
                with new_db:
                    new_db.execute(
                        "DELETE FROM cursors WHERE owner LIKE 'destination:%' AND peer IN (?, ?)",
                        (source_id, replacement_id),
                    )
                    new_db.execute(
                        'CREATE TABLE destination_migration (source INTEGER, replacement INTEGER)'
                    )
                    new_db.execute('INSERT INTO destination_migration VALUES (?, ?)', (source_id, replacement_id))
        os.fsync(temp.fileno())
        os.link(temp.name, target)
        directory = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def migrate_invite_destination(root, expected_config, replacement_id):
    """Save a Telegram-verified destination change if the inbox settings match."""
    root = Path(root)
    source_id = expected_config.get('destination')
    if type(source_id) is not int or not -CHANNEL_MARK <= source_id < 0:
        raise ValueError('The old invite destination must be a basic group.')
    if type(replacement_id) is not int or not -(2**63) < replacement_id < -CHANNEL_MARK:
        raise ValueError('The replacement invite destination must be a supergroup.')
    if expected_config.get('topic') is not None:
        raise ValueError('A basic group cannot have a destination topic.')

    updated = {**expected_config, 'destination': replacement_id}
    config_path = root / CONFIG_FILE
    with locked(root):
        current = read_json(config_path, {})
        if current == updated:
            return True
        if current != expected_config:
            return False

        private = root / STATE_DIRECTORY
        source = private / f'{source_id}-0.sqlite'
        target = private / f'{replacement_id}-0.sqlite'
        if target.exists():
            if not _belongs_to_migration(target, source_id, replacement_id):
                raise InviteMigrationConflict('The replacement already has invite inbox state.')
        elif source.exists():
            _publish_state(source, target, source_id, replacement_id)
        atomic_json(config_path, updated)
    return True
