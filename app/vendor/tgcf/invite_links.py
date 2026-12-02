"""Recognize Telegram invite links without opening them."""

import re
from urllib.parse import parse_qsl, unquote, urlsplit


_HOSTS = {"t.me", "telegram.me", "telegram.dog"}
_TOKEN = re.compile(r"[A-Za-z0-9_-]+")
_URL = re.compile(
    r"(?<![\w./:@?=&%#\\-])"
    r"(?:https?://|tg://|(?:www\.)?(?:t\.me|telegram\.(?:me|dog))/)"
    r"""[^\s<>"'«»“”‘’\[\]{}(),;]+""",
    re.IGNORECASE,
)


def _url_parts(url):
    url = url.strip()
    if any(ord(char) < 33 for char in url):
        return None
    if "://" not in url:
        url = "https://" + url
    try:
        return urlsplit(url)
    except ValueError:
        return None


def _key(url):
    """Return one normalized key if the entire URL points to an invite."""
    parts = _url_parts(url)
    if parts is None:
        return None

    scheme = parts.scheme.lower()
    host = parts.netloc.lower().removeprefix("www.")
    path = unquote(parts.path).rstrip("/")
    if scheme == "tg" and parts.netloc.lower() in {"join", "addlist"} and not path:
        is_folder = host == "addlist"
        param = "slug" if is_folder else "invite"
        tokens = [value for name, value in parse_qsl(parts.query, keep_blank_values=True) if name == param]
        if len(tokens) != 1:
            return None
        token = tokens[0]
    elif scheme in {"http", "https"} and host in _HOSTS:
        if path.startswith("/+"):
            token = path[2:]
            # Telegram also uses t.me/+<number> for phone-number links.
            if token.isdecimal():
                return None
            is_folder = False
        else:
            segments = path.split("/")
            if len(segments) != 3 or segments[1].lower() not in {"joinchat", "addlist"}:
                return None
            is_folder = segments[1].lower() == "addlist"
            token = segments[2]
    else:
        return None

    if not _TOKEN.fullmatch(token):
        return None
    return ("folder:" if is_folder else "chat:") + token


def _message_urls(message, *, include_buttons=True):
    text = getattr(message, "raw_text", None) or getattr(message, "message", "") or ""
    urls = [match.group().rstrip(".!:?") for match in _URL.finditer(text)]
    urls.extend(getattr(entity, "url", None) for entity in getattr(message, "entities", None) or ())
    if include_buttons:
        markup = getattr(message, "reply_markup", None)
        for row in getattr(markup, "rows", None) or ():
            urls.extend(getattr(button, "url", None) for button in getattr(row, "buttons", None) or ())

    return (url for url in urls if isinstance(url, str))


def invite_keys(message, *, include_buttons=True):
    """Find exact invite identities in message text, hidden links, and buttons.

    Chat-link aliases share a key. Invite codes are case-sensitive, and a
    shared chat-folder slug remains distinct from an individual chat invite.
    """
    return {key for url in _message_urls(message, include_buttons=include_buttons) if (key := _key(url))}


def has_invoice_link(message):
    """Recognize Telegram invoice links in text, entities, or URL buttons."""
    for url in _message_urls(message):
        parts = _url_parts(url)
        if parts is None:
            continue
        host = parts.netloc.lower().removeprefix("www.")
        path = unquote(parts.path).rstrip("/")
        if parts.scheme == "tg" and host == "invoice" and not path:
            if any(name == "slug" and _TOKEN.fullmatch(value)
                   for name, value in parse_qsl(parts.query)):
                return True
        if parts.scheme in {"http", "https"} and host in _HOSTS:
            if re.fullmatch(r"/(?:invoice/|\$)[A-Za-z0-9_-]+", path, re.IGNORECASE):
                return True
    return False


def invite_url(key):
    """Return a canonical Telegram URL for an extracted invite key."""
    kind, _, token = key.partition(":")
    if kind not in {"chat", "folder"} or not _TOKEN.fullmatch(token):
        raise ValueError("Invalid Telegram invite key")
    if kind == "folder":
        return "https://t.me/addlist/" + token
    return ("https://t.me/joinchat/" if token.isdecimal() else "https://t.me/+") + token
