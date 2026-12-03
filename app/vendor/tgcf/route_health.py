"""Persistent route health and explicit recovery policies; never reset progress."""
import hashlib
import json
import os
import time
from pathlib import Path
from tgcf.backup_routes import peer_key
from tgcf.state_store import locked, read_json, update_json


def state_root():
    cwd = Path.cwd()
    return Path(os.environ.get('TGCF_STATE_ROOT') or (cwd.parent.parent if cwd.parent.name == '.tgcf_multi' else cwd))


def signature(route, account):
    return hashlib.sha256(json.dumps([str(route.get('source')), list(map(str, route.get('dest', []))), account]).encode()).hexdigest()


def history_binding(route):
    """The fields that must stay fixed for a running history job."""
    return [peer_key(route.get('source', '')), list(map(peer_key, route.get('dest', []))),
            int(route.get('end') or 0), bool(route.get('use_this', True))]


def history_route_current(root, account, key, binding, *, check_pauses=False):
    root = Path(root)
    with locked(root):
        assignments = read_json(root / 'tgcf.accounts.json').get('assignments', {})
        if assignments.get(key) != account:
            return False
        if check_pauses and (read_json(root / '.tgcf_paused_users.json', {}).get(account)
                             or read_json(root / '.tgcf_paused.json', {}).get(key)):
            return False
        return any(route.get('connection_id') == key and history_binding(route) == binding
                   for route in read_json(root / 'tgcf.config.json').get('forwards', []))


HISTORY_RECEIPTS = '.tgcf_history_deliveries.json'


class HistoryReceipts:
    """Keep accepted destinations until the history checkpoint is committed."""

    def __init__(self, root, account, key, binding, credential):
        self.root, self.account, self.key, self.binding = Path(root), account, key, binding
        self.credential = credential
        self.path = self.root / HISTORY_RECEIPTS

    def _matches(self, route):
        return (route.get('owner'), route.get('binding'), route.get('credential')) == (
            self.account, self.binding, self.credential,
        )

    def for_message(self, message_id):
        route = read_json(self.path, {}).get(self.key, {})
        if self._matches(route):
            return route.get('messages', {}).get(str(message_id), {})
        return {}

    def record(self, message_id, destination, delivery_id, reference=None):
        def remember(data):
            route = data.setdefault(self.key, {})
            if not self._matches(route):
                route.clear()
                route.update(owner=self.account, binding=self.binding, credential=self.credential, messages={})
            route['messages'].setdefault(str(message_id), {})[str(destination)] = {
                'id': delivery_id, 'reference': reference,
            }
        with locked(self.root):
            if history_route_current(self.root, self.account, self.key, self.binding):
                update_json(self.path, remember, {})


def prune_history_receipts(root, key, *, through=None):
    path = Path(root) / HISTORY_RECEIPTS
    with locked(root):
        route = read_json(path, {}).get(key)
        if route is None:
            return
        def prune(data):
            if through is not None:
                route['messages'] = {mid: copies for mid, copies in route['messages'].items()
                                     if int(mid) > through}
                if route['messages']:
                    data[key] = route
                    return
            data.pop(key, None)
        update_json(path, prune, {})


def health(root):
    return read_json(Path(root) / '.tgcf_route_health.json', {})


def report(key, **fields):
    update_json(state_root() / '.tgcf_route_health.json', lambda data: data.setdefault(key, {}).update(fields, updated_at=time.time()), {})


def block(route, reason, detail, message_id=None):
    data = route.dict() if hasattr(route, 'dict') else route
    report(data['connection_id'], state='blocked', reason=reason, detail=detail,
           signature=signature(data, os.environ.get('TGCF_ACCOUNT', '')),
           blocked_message=message_id, last_error_at=time.time())


def runnable(route, account, states):
    item = states.get(route['connection_id'], {})
    return item.get('state') != 'blocked' or item.get('signature') != signature(route, account)


def skip_allowed(key):
    return bool(read_json(state_root() / '.tgcf_route_policies.json', {}).get(key, {}).get('skip_unavailable'))


def restriction(error):
    name = type(error).__name__
    if name == 'ChatForwardsRestrictedError': return 'protected_content'
    if name == 'PremiumAccountRequiredError': return 'premium_required'
    if name in ('MediaEmptyError', 'MediaInvalidError'): return 'unsupported_media'
    if name == 'BadRequestError' and 'MEDIA_INVALID' in str(error): return 'unsupported_media'
    if name == 'TypeError' and 'MessageMediaPaidMedia' in str(error): return 'paid_media'
    return None


def source_link(message):
    from telethon.tl.types import PeerChannel
    from telethon.utils import resolve_id
    chat_id = message.chat_id
    if isinstance(chat_id, int):
        ident, peer_type = resolve_id(chat_id)
        if peer_type is PeerChannel:
            return f'https://t.me/c/{ident}/{message.id}'
    return None
