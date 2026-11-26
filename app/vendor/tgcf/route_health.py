"""Persistent route health and explicit recovery policies; never reset progress."""
import hashlib
import json
import os
import time
from pathlib import Path
from tgcf.state_store import read_json, update_json


def state_root():
    cwd = Path.cwd()
    return Path(os.environ.get('TGCF_STATE_ROOT') or (cwd.parent.parent if cwd.parent.name == '.tgcf_multi' else cwd))


def signature(route, account):
    return hashlib.sha256(json.dumps([str(route.get('source')), list(map(str, route.get('dest', []))), account]).encode()).hexdigest()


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
    from telethon.utils import resolve_id
    ident, _ = resolve_id(message.chat_id)
    return f'https://t.me/c/{ident}/{message.id}'
