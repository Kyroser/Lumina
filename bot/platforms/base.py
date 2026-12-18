"""Publisher adapter interface.

Every platform adapter implements the same four methods:

  validate()    -> list of configuration problems (no network, no side effects)
  format()      -> Formatted plan: exactly what would be sent (dry-run/preview)
  send()        -> SendResult; raises classified PlatformError on failure
  healthcheck() -> dict(ok, error_kind, message, latency_ms, details)

The pipeline (bot/publish.py) owns all state mutations. Adapters never touch
state.json or queue.json, so they are easy to test and safe to run dry.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from bot.config import Config
from bot.models import Post, Variant

log = logging.getLogger(__name__)


@dataclass
class Formatted:
    """Platform-independent preview of what ``send`` would deliver."""

    platform: str
    plain: str
    parts: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class SendResult:
    ok: bool = True
    external_id: str = ""
    message: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


class Publisher(ABC):
    name = "base"

    def __init__(self, cfg: Config, dry_run: bool = False) -> None:
        self.cfg = cfg
        self.dry_run = bool(dry_run)

    @abstractmethod
    def validate(self) -> list[str]:
        """Return a list of human-readable configuration problems."""

    @abstractmethod
    def format(self, post: Post, variant: Variant) -> Formatted:
        """Build the send plan without touching the network."""

    @abstractmethod
    def send(self, post: Post, variant: Variant) -> SendResult:
        """Publish one variant. Raises PlatformError subclasses on failure."""

    @abstractmethod
    def healthcheck(self) -> dict[str, Any]:
        """Check credentials / channel access. Never raises PlatformError."""

    # -- shared platform rules ---------------------------------------------
    def assisted_mode(self) -> bool:
        """True when config sets ``platforms.<name>.mode: assisted``.

        The pipeline then skips ``send`` and builds a manual pack instead.
        """
        cfg = getattr(self, "cfg", None)
        if cfg is None:
            return False
        pcfg = cfg.platform_cfg(self.name)
        return str(pcfg.get("mode") or "").strip().lower() == "assisted"

    def accepts_language(self, language: str) -> bool:
        """False when ``focus_language`` pins this platform to other language(s)."""
        cfg = getattr(self, "cfg", None)
        if cfg is None:
            return True
        from bot.platforms.rules import platform_accepts_language

        return platform_accepts_language(cfg, self.name, language)
