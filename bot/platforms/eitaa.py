"""Eitaa (ایتا) channel publisher.

⚠️ VERIFY AGAINST EITAA / EITAAYAR DOCS BEFORE ENABLING:
  https://developer.eitaa.com  and  https://eitaayar.ir

What is assumed here (all configurable in config.yaml):

1. Endpoint ``https://eitaayar.ir/api/<TOKEN>/<method>`` (configured as
   ``platforms.eitaa.base_url``; the prefix BEFORE the token, ending in ``/``).
   The adapter appends the slash automatically if you forget it.
2. Responses are a Telegram-like JSON envelope ``{"ok": true, "result": ...}``.
   If EitaaYar returns a different shape, check the adapter/keep it disabled.
3. HTML parse mode is optional and unverified: if Eitaa rejects our HTML the
   shared BotApiPublisher retries the chunk as plain text automatically.
4. Photos/albums/polls/blockquotes/pre are disabled by default because their
   method names and payloads are unverified. Text-only posts are sent; media
   stays in assisted packs so you can attach it manually. Enable the feature
   flags in config.yaml only after testing them against the live API.

GEO-BLOCK: like Bale, Eitaa is an Iranian service that may refuse connections
from GitHub Actions runners (foreign IPs). Connection failures and non-JSON
403/451 responses become GeoBlockedError -> the pipeline creates a manual
assisted pack instead of failing the post. Use a self-hosted runner in Iran
for automatic publishing.
"""

from __future__ import annotations

from typing import Any

from bot.platforms.botapi import BotApiPublisher


class EitaaPublisher(BotApiPublisher):
    name = "eitaa"
    TITLE = "Eitaa"
    # Prefix before the token; keep the trailing slash.
    DEFAULT_BASE_URL = "https://eitaayar.ir/api/"
    DEFAULT_TOKEN_ENV = "EITAA_BOT_TOKEN"
    DEFAULT_CHANNEL_ENV = "EITAA_CHANNEL_ID"

    DEFAULT_FEATURES = {
        **BotApiPublisher.DEFAULT_FEATURES,
        "polls": False,          # unverified on Eitaa/EitaaYar
        "photos": False,         # sendPhoto/sendFile payload unverified -> text only by default
        "album": False,
        "blockquote": False,
        "pre": False,
        "caption_limit": 1024,
    }

    DEFAULT_GEO_BLOCK = {
        **BotApiPublisher.DEFAULT_GEO_BLOCK,
        "enabled": True,
        "status_codes": [403, 451],
        "keywords": [
            "geo", "region", "country", "blocked", "not available",
            "access denied", "forbidden", "cloudflare", "captcha", "sanction",
        ],
        "connection_errors_are_geo": True,
        "non_json_forbidden_is_geo": True,
    }

    def __init__(self, cfg: Any, dry_run: bool = False) -> None:
        super().__init__(cfg, dry_run=dry_run)
        # The prefix before the token ends with "/" (e.g. ".../api/TOKEN/method").
        self.base_url = self.base_url.rstrip("/") + "/"
        self.client.base_url = self.base_url
