"""Recognize Telegram invite links without opening them."""

import re
from urllib.parse import parse_qsl, unquote, urlsplit

from telethon.tl.types import MessageEntityUrl


_HOSTS = {"t.me", "telegram.me", "telegram.dog"}
_TOKEN = re.compile(r"[A-Za-z0-9_-]+")
_TEXT_LIMIT_UTF16_BYTES = 4096 * 2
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


def _message_text(message):
    return getattr(message, "raw_text", None) or getattr(message, "message", "") or ""


def _text_urls(text):
    return (match.group().rstrip(".!:?") for match in _URL.finditer(text))


def _message_urls(message, *, include_buttons=True):
    text = _message_text(message)
    entities = getattr(message, "entities", None) or ()
    spans = sorted((entity.offset, entity.length) for entity in entities if isinstance(entity, MessageEntityUrl))
    urls = []
    if spans:
        # Telegram entity offsets count UTF-16 code units. Use the exact URL
        # spans and scan only the surrounding text for unmarked URLs.
        encoded = text.encode("utf-16-le")
        end = 0
        for offset, length in spans:
            start, stop = 2 * offset, 2 * (offset + length)
            if not end <= start < stop <= len(encoded):
                continue
            urls.extend(_text_urls(encoded[end:start].decode("utf-16-le", errors="ignore")))
            urls.append(encoded[start:stop].decode("utf-16-le", errors="ignore"))
            end = stop
        urls.extend(_text_urls(encoded[end:].decode("utf-16-le", errors="ignore")))
    else:
        urls.extend(_text_urls(text))
    urls.extend(getattr(entity, "url", None) for entity in entities)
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


def invite_text_copy(message, keys):
    """Keep the caption and make links from hidden entities and buttons visible."""
    text = _message_text(message)
    visible = {key for url in _text_urls(text) if (key := _key(url))}
    extra = "\n".join(invite_url(key) for key in sorted(keys - visible))
    body = "\n\n".join(part for part in (text, extra) if part)
    if len(body.encode("utf-16-le")) <= _TEXT_LIMIT_UTF16_BYTES:
        return body
    return None


def invite_link_batch(keys):
    """Pack as many whole invite URLs as fit in one Telegram message."""
    urls, included = [], set()
    size = 0
    for key in sorted(keys):
        url = invite_url(key)
        if 2 * len(url) > _TEXT_LIMIT_UTF16_BYTES:
            continue
        added = 2 * (len(url) + bool(urls))  # Canonical URLs are ASCII.
        if size + added > _TEXT_LIMIT_UTF16_BYTES:
            break
        urls.append(url)
        included.add(key)
        size += added
    return "\n".join(urls), included
