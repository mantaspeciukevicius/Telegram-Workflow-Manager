"""Verify invite extraction and deduplication without Telegram access."""

import unittest
from types import SimpleNamespace

from telethon.tl.types import MessageEntityUrl

from tgcf.invite_links import has_invoice_link, invite_keys, invite_url


class InviteLinksTests(unittest.TestCase):
    def test_literal_url_entity_uses_utf16_and_excludes_adjacent_punctuation(self):
        url = 'https://t.me/+InviteToken'
        prefix = '🚀 Join '
        entity = MessageEntityUrl(offset=len(prefix.encode('utf-16-le')) // 2, length=len(url))
        for suffix in ('—comment', '-comment', '。', '🚀'):
            with self.subTest(suffix=suffix):
                self.assertEqual(invite_keys(SimpleNamespace(
                    message=prefix + url + suffix, entities=[entity]
                )), {'chat:InviteToken'})
    def test_chat_aliases_are_identical_but_tokens_remain_case_sensitive(self):
        message = SimpleNamespace(raw_text=(
            "https://t.me/+Ab_cd-01, telegram.me/joinchat/Ab_cd-01. "
            "(tg://join?invite=Ab_cd-01) https://www.telegram.dog/%2BAb_cd-01?foo=bar "
            "https://t.me/+ab_cd-01"
        ))
        self.assertEqual(invite_keys(message), {"chat:Ab_cd-01", "chat:ab_cd-01"})

    def test_hidden_urls_buttons_and_folders(self):
        message = SimpleNamespace(
            message="Open the links for both the group and the folder",
            entities=[SimpleNamespace(url="https://t.me/+SameCode")],
            reply_markup=SimpleNamespace(rows=[SimpleNamespace(buttons=[
                SimpleNamespace(url="tg://addlist?slug=SameCode"),
                SimpleNamespace(url="https://t.me/addlist/SameCode"),
                SimpleNamespace(text="Not a URL button"),
            ])]),
        )
        self.assertEqual(invite_keys(message), {"chat:SameCode", "folder:SameCode"})

    def test_rejects_unrelated_or_embedded_urls(self):
        message = SimpleNamespace(raw_text=(
            "https://t.me.evil/+Spoof "
            "https://t.me@evil.example/+Spoof "
            "https://evil.example/?url=https://t.me/+Nested "
            "https://evil.example/t.me/+Nested "
            "evil.example/t.me/+Nested "
            "https://t.me/+37061234567 "
            "https://t.me/+Code/extra "
            "https://t.me/public_channel/12 "
            "tg://join?invite=Many&invite=Tokens "
            "https://t.me/joinchat/"
        ))
        self.assertEqual(invite_keys(message), set())

    def test_canonical_urls_round_trip(self):
        keys = {"chat:Ab_cd-01", "folder:Ab_cd-01", "chat:123456"}
        message = SimpleNamespace(message="\n".join(invite_url(key) for key in keys))
        self.assertEqual(invite_keys(message), keys)

    def test_invoice_urls_require_telegram_and_a_slug(self):
        for url in ("t.me/$Invoice1", "https://t.me/invoice/Invoice1", "tg://invoice?slug=Invoice1"):
            with self.subTest(url=url):
                self.assertTrue(has_invoice_link(SimpleNamespace(message=f"Pay at {url}.")))
                self.assertTrue(has_invoice_link(SimpleNamespace(entities=[SimpleNamespace(url=url)])))
        for url in ("https://t.me.evil/invoice/Invoice1", "https://t.me/invoice", "tg://invoice?slug="):
            with self.subTest(url=url):
                self.assertFalse(has_invoice_link(SimpleNamespace(message=url)))
