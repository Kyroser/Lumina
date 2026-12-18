"""Rubika (روبیکا) channel publisher.

⚠️ VERIFY AGAINST RUBIKA BOT API DOCS BEFORE ENABLING:
  https://docs.rubika.ir  /  https://botapi.rubika.ir

What is assumed here (all configurable in config.yaml):

1. Endpoint ``https://botapi.rubika.ir/v3/<TOKEN>/<method>`` (configured as
   ``platforms.rubika.base_url``; the prefix BEFORE the token, ending in ``/``).
   The adapter appends the slash automatically if you forget it.
2. Rubika's v3 responses are commonly ``{"status": "OK", "data": {...}}``
   (errors carry ``status`` / ``status_det``). ``RubikaClient`` normalises that
   envelope to the Bot API ``result`` shape and falls back to the standard
   ``{"ok": ...}`` classifier for Telegram-like envelopes. If the live API
   differs, verify and adjust this adapter before enabling.
3. Photos/albums/polls/blockquotes/pre are disabled by default because their
   payloads are unverified. Text-only posts are sent; media stays in the
   assisted pack so you can attach it manually.
4. Healthchecks call ``getMe`` / ``getChat`` like Bale/Telegram. If Rubika does
   not implement them, a healthcheck may report an error while sends that use
   only ``sendMessage`` can still work — verify before relying on it.

GEO-BLOCK: Rubika is an Iranian service and may refuse foreign IPs (GitHub
Actions runners). Connection failures and non-JSON 403/451 pages become
GeoBlockedError -> manual assisted pack. Use a self-hosted runner in Iran for
automatic publishing.
"""

from __future__ import annotations

import json
from typing import Any

from bot.platforms.botapi import BotApiClient, BotApiPublisher
from bot.platforms.botapi import classify_http_error


class RubikaClient(BotApiClient):
    """BotApiClient that understands Rubika's ``status``/``data`` envelope."""

    def __init__(self, base_url: str, token: str, **kwargs: Any) -> None:
        super().__init__(base_url, token, **kwargs)
        # Rubika's base URL is a prefix before the token and keeps its slash
        # (e.g. "https://botapi.rubika.ir/v3/" + TOKEN + "/sendMessage").
        self.base_url = self.base_url.rstrip("/") + "/"

    def _parse_response(self, method: str, response: Any) -> Any:
        status = int(getattr(response, "status_code", 0) or 0)
        text = str(getattr(response, "text", "") or "")
        try:
            data = response.json()
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict) and "ok" not in data and "status" in data:
            state = str(data.get("status") or "").strip().upper()
            if state in ("OK", "SUCCESS", "200") and status < 400:
                result = data.get("data")
                return result if result is not None else {}
            raw_code = data.get("status_code") or data.get("code") or status or 400
            try:
                code = int(raw_code)
            except (TypeError, ValueError):
                code = status if 400 <= status < 600 else 400
            description = (
                data.get("status_det")
                or data.get("description")
                or data.get("message")
                or data.get("status")
                or "unknown error"
            )
            synthetic = json.dumps({"ok": False, "error_code": code, "description": str(description)})
            http_status = code if 400 <= code < 600 else (status if 400 <= status < 600 else 400)
            raise classify_http_error(http_status, synthetic, self.geo_block, self.label, method=method)
        return super()._parse_response(method, response)


class RubikaPublisher(BotApiPublisher):
    name = "rubika"
    TITLE = "Rubika"
    # Prefix before the token; keep the trailing slash.
    DEFAULT_BASE_URL = "https://botapi.rubika.ir/v3/"
    DEFAULT_TOKEN_ENV = "RUBIKA_BOT_TOKEN"
    DEFAULT_CHANNEL_ENV = "RUBIKA_CHANNEL_ID"
    CLIENT_CLS = RubikaClient

    DEFAULT_FEATURES = {
        **BotApiPublisher.DEFAULT_FEATURES,
        "polls": False,          # unverified on Rubika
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
        # The prefix before the token ends with "/" (e.g. ".../v3/TOKEN/method").
        self.base_url = self.base_url.rstrip("/") + "/"
        self.client.base_url = self.base_url
