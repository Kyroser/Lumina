"""Publisher registry.

Part 1 ships: telegram, bale (shared Bot API publisher).
Part 3 adds: eitaa, rubika (conservative Telegram-like adapters), x (API v2
text-only adapter) and instagram (assisted mode or Graph API adapter). Every
uncertain third-party detail is isolated in its adapter/config and documented
with a "VERIFY" note. Unknown platform names in config.yaml are reported by
``python -m bot validate`` and skipped safely.
"""

from __future__ import annotations

import logging
from typing import Any

from bot.config import Config
from bot.errors import ConfigError
from bot.platforms.bale import BalePublisher
from bot.platforms.base import Formatted, Publisher, SendResult
from bot.platforms.eitaa import EitaaPublisher
from bot.platforms.instagram import InstagramPublisher
from bot.platforms.rubika import RubikaPublisher
from bot.platforms.telegram import TelegramPublisher
from bot.platforms.x import XPublisher

log = logging.getLogger(__name__)

PUBLISHERS: dict[str, type[Publisher]] = {
    "telegram": TelegramPublisher,
    "bale": BalePublisher,
    "eitaa": EitaaPublisher,
    "rubika": RubikaPublisher,
    "x": XPublisher,
    "instagram": InstagramPublisher,
}

# Kept for callers/UI that display planned adapters. All four Part 3 adapters
# are available now, so nothing is planned here anymore.
PLANNED_PLATFORMS: dict[str, str] = {}


def build_publisher(name: str, cfg: Config, dry_run: bool = False) -> Publisher:
    key = str(name or "").strip().lower()
    cls = PUBLISHERS.get(key)
    if cls is None:
        raise ConfigError(f"Platform adapter '{key or name}' is not available (unknown platform)")
    return cls(cfg, dry_run=dry_run)


def build_publishers(cfg: Config, names: list[str] | None = None, dry_run: bool = False) -> dict[str, Publisher]:
    """Instantiate adapters for enabled (and known) platforms, in config order."""
    wanted = names if names is not None else cfg.enabled_platforms()
    result: dict[str, Publisher] = {}
    for name in wanted:
        key = str(name or "").strip().lower()
        if key not in PUBLISHERS:
            log.warning("Platform '%s' in config.yaml has an unknown adapter name; skipping", name)
            continue
        result[key] = build_publisher(key, cfg, dry_run=dry_run)
    return result


__all__ = [
    "PUBLISHERS",
    "PLANNED_PLATFORMS",
    "Formatted",
    "Publisher",
    "SendResult",
    "build_publisher",
    "build_publishers",
]
