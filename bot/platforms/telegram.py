"""Telegram channel publisher (official Bot API, https://api.telegram.org).

Interface: validate(), format(), send(), healthcheck() — see base.py.
Everything Telegram-specific is inherited from BotApiPublisher; this file
only pins Telegram's defaults:

* message limit 4096 (we split at 3800 to stay safe with tags/UTF-16),
* photo caption limit 1024 (longer texts become photo + follow-up message),
* native polls supported (regular and quiz),
* angle-bracket HTML: <b>, <i>, <a>, <code>, <pre>, <blockquote>.
"""

from __future__ import annotations

from bot.platforms.botapi import BotApiPublisher


class TelegramPublisher(BotApiPublisher):
    name = "telegram"
    TITLE = "Telegram"
    DEFAULT_BASE_URL = "https://api.telegram.org/bot"
    DEFAULT_TOKEN_ENV = "TELEGRAM_BOT_TOKEN"
    DEFAULT_CHANNEL_ENV = "TELEGRAM_CHANNEL_ID"

    DEFAULT_FEATURES = {
        **BotApiPublisher.DEFAULT_FEATURES,
        "polls": True,
        "photos": True,
        "album": True,
        "blockquote": True,
        "pre": True,
        "caption_limit": 1024,
    }

    # Telegram's API itself is reachable from GitHub runners, so a connection
    # error is treated as a normal transient network problem, not a geo-block.
    DEFAULT_GEO_BLOCK = {
        **BotApiPublisher.DEFAULT_GEO_BLOCK,
        "enabled": True,
        "status_codes": [403, 451],
        "keywords": [],
        "connection_errors_are_geo": False,
        "non_json_forbidden_is_geo": False,
    }
