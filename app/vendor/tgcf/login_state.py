"""Persist a completed Telegram user login against its original account settings."""

from pathlib import Path

from tgcf.session_health import fingerprint, record_check
from tgcf.state_store import EditConflict, atomic_json, locked, read_json
from tgcf.web_ui.telegram_tools import account_login


def save_user_session(root, account, login_at_start, result, *, phone_at_start=None):
    if not result.get('session') or not result.get('user_id'):
        raise ValueError('Login is not complete.')
    root = Path(root)
    master_path = root / 'tgcf.config.json'
    accounts_path = root / 'tgcf.accounts.json'
    with locked(root):
        master = read_json(master_path)
        accounts = read_json(accounts_path)
        current = account_login(master, accounts, account)
        slot = accounts.get(account, {})
        if (fingerprint(current) != fingerprint(login_at_start)
                or (phone_at_start is not None and slot.get('phone') != phone_at_start)):
            raise EditConflict('Account settings changed during login. Start again.')
        expected = slot.get('user_id')
        if expected and int(expected) != result['user_id']:
            raise ValueError('Wrong Telegram account. Sign in with the account already assigned to this slot.')
        if account == 'user1':
            master['login'].update(SESSION_STRING=result['session'], user_type=1)
            atomic_json(master_path, master)
        else:
            slot.update(session_string=result['session'], user_id=result['user_id'], name=result['name'])
            atomic_json(accounts_path, accounts)
        record_check(root, account, account_login(master, accounts, account), 'authorized')
