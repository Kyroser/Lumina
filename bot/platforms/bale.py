"""Bale (بله) channel publisher.

⚠️ VERIFY AGAINST OFFICIAL BALE DOCS BEFORE ENABLING:
  https://docs.bale.ai  (Bot API section; docs are in Persian)

What is assumed here (all of it is configurable in config.yaml, so you can
fix it without touching code):

1. Base URL ``https://tapi.bale.ai/bot<TOKEN>/<method>``. This is the
   Telegram-compatible endpoint Bale has documented for bots. If Bale gives
   you a newer base URL, set ``platforms.bale.base_url`` to the prefix BEFORE
   the token (it must end with ``bot``).
2. HTML parse mode exists and understands <b>, <a>, <code>, <pre>.
   ``blockquote`` is disabled by default because we have NOT verified it.
   If HTML is rejected, BotApiPublisher automatically retries the message as
   plain text, so a wrong guess does not lose the post.
3. Message limit 4096 / caption limit 1024 (same as Telegram). If Bale's
   limits are smaller, lower ``max_message_chars`` / ``features.caption_limit``.
4. Native polls: NOT verified -> disabled by default. A poll block is then
   rendered as normal text. If you test that Bale accepts sendPoll with
   Telegram's payload, set ``platforms.bale.features.polls: true``.
5. Media groups (albums): NOT verified -> keep ``features.album: false`` if
   albums fail; with album off only the first photo is sent.

GEO-BLOCK: Bale is an Iranian service and may refuse connections from foreign
IPs such as GitHub Actions runners. Defaults:
  * connection errors (DNS/connect/SSL) => GeoBlockedError (assisted fallback)
  * any non-JSON 403/451 page => GeoBlockedError
  * JSON Bot API 403 with geo keywords in the description => GeoBlockedError
When that happens the pipeline builds an "assisted pack" and sends it to your
admin chat instead of failing the post. Run the self-hosted runner guide
(GUIDE.md) to publish from an Iranian IP.
"""

from __future__ import annotations

from bot.platforms.botapi import BotApiPublisher


class BalePublisher(BotApiPublisher):
    name = "bale"
    TITLE = "Bale"
    DEFAULT_BASE_URL = "https://tapi.bale.ai/bot"
    DEFAULT_TOKEN_ENV = "BALE_BOT_TOKEN"
    DEFAULT_CHANNEL_ENV = "BALE_CHANNEL_ID"

    DEFAULT_FEATURES = {
        **BotApiPublisher.DEFAULT_FEATURES,
        "polls": False,          # unverified on Bale
        "photos": True,
        "album": False,          # unverified on Bale; set true in config if tested
        "blockquote": False,     # unverified on Bale
        "pre": True,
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
