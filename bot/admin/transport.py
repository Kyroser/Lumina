"""Admin chat transport: one bot (Telegram or Bale) talks to the owner privately.

The admin chat is deliberately separate from the publishing channels: the bot
only answers messages coming from ``admin.chat_id`` (and optionally only from
the user ids in ``admin.allowed_user_ids``).
"""

from __future__ import annotations

import logging
from typing import Any

from bot.config import Config
from bot.errors import PlatformError
from bot.platforms.botapi import BotApiClient
from bot.utils import strip_html, truncate

log = logging.getLogger(__name__)

DEFAULT_ADMIN_BASE = {
    "telegram": "https://api.telegram.org/bot",
    "bale": "https://tapi.bale.ai/bot",  # verify with Bale docs
}


def admin_base_url(cfg: Config) -> str:
    transport = cfg.admin_transport()
    platform = cfg.platform_cfg(transport)
    return str(platform.get("base_url") or DEFAULT_ADMIN_BASE.get(transport) or DEFAULT_ADMIN_BASE["telegram"]).strip()


def admin_transport_summary(cfg: Config) -> dict[str, Any]:
    transport = cfg.admin_transport()
    token_env = str(cfg.get("admin.token_env", "ADMIN_BOT_TOKEN") or "ADMIN_BOT_TOKEN")
    token_source = token_env
    if not cfg.secret(token_env):
        token_source = cfg.platform_token_env(transport) or ""
    return {
        "transport": transport,
        "base_url": admin_base_url(cfg),
        "chat_id_configured": bool(cfg.admin_chat_id()),
        "token_env": token_source,
        "token_configured": bool(cfg.admin_token()),
        "allowed_user_ids": [str(item) for item in cfg.get_list("admin.allowed_user_ids", [])],
    }


def build_admin_client(cfg: Config, dry_run: bool = False) -> BotApiClient | None:
    """Return a Bot API client for the admin chat, or None if no token is set."""
    token = cfg.admin_token()
    if not token:
        log.debug("Admin bot token is not configured; admin chat disabled")
        return None
    return BotApiClient(
        admin_base_url(cfg),
        token,
        label=f"admin-{cfg.admin_transport()}",
        dry_run=dry_run,
        geo_block={"enabled": False},
        timeout=20.0,
        max_attempts=2,
        base_delay=1.5,
        max_delay=8.0,
    )


def send_admin_text(
    cfg: Config,
    client: BotApiClient | None,
    text: str,
    *,
    plain: bool = False,
    silent: bool = False,
    dry_run: bool = False,
) -> bool:
    """Send a message to the configured admin chat. Never raises."""
    chat_id = cfg.admin_chat_id()
    if dry_run or client is None or not chat_id:
        return False
    limit = cfg.get_int("limits.admin_reply_chars", 3600)
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": truncate(str(text or ""), limit),
        "disable_web_page_preview": True,
        "disable_notification": bool(silent),
    }
    if not plain:
        payload["parse_mode"] = "HTML"
    try:
        client.call("sendMessage", payload, retry=True)
        return True
    except PlatformError as exc:
        if not plain:
            # HTML rejected (or other format error): retry as plain text once.
            payload.pop("parse_mode", None)
            payload["text"] = strip_html(payload["text"])
            try:
                client.call("sendMessage", payload, retry=True)
                return True
            except PlatformError as exc2:
                log.warning("Admin message failed (plain fallback): %s", exc2)
                return False
        log.warning("Admin message failed: %s", exc)
        return False
