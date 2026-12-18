"""config.yaml loading, ${ENV} expansion and typed accessors.

Secrets never live in config.yaml. The YAML only *names* the environment
variable that holds a secret (``token_env: TELEGRAM_BOT_TOKEN``) or references
it as ``${TELEGRAM_CHANNEL_ID}`` which is expanded from the environment
(``${VAR}`` -> "" when unset, ``${VAR:-fallback}`` -> fallback).
"""

from __future__ import annotations

import copy
import logging
import os
import re
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from bot.errors import ConfigError

log = logging.getLogger(__name__)

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")

PLATFORM_ORDER = ("telegram", "bale", "eitaa", "rubika", "x", "instagram")

# Code-level defaults. config.yaml is shipped fully populated; these keep the
# bot working if a user deletes a section or adds a minimal config in tests.
DEFAULTS: dict[str, Any] = {
    "project": {
        "name": "Lumina",
        "timezone": "Asia/Tehran",
        "languages": ["fa", "en"],
        "primary_language": "fa",
    },
    "paths": {
        "state": "data/state.json",
        "queue": "data/queue.json",
        "commands_dir": "data/commands",
        "commands_archive": "data/commands/archive",
        "assisted_dir": "data/assisted",
        "reports_dir": "data/reports",
        "tools": "data/tools.json",
        "angles": "data/angles.json",
        "persona": "data/persona.md",
        "banned_phrases": "data/banned_phrases.json",
        "brand": "data/brand.yaml",
        "cta": "data/cta.yaml",
        "notes": "data/notes",
        "media": "media",
        "dashboard_out": "docs",
        "dashboard_src": "dashboard",
    },
    "channel": {"name": "Lumina", "signature": "", "link_preview": False},
    "schedule": {
        "min_gap_minutes": 45,
        "max_late_hours": 12,
        "default_jitter_minutes": 6,
        "windows": {
            "telegram": {"start": "08:00", "end": "23:00"},
            "bale": {"start": "08:00", "end": "23:00"},
            "eitaa": {"start": "08:00", "end": "23:00"},
            "rubika": {"start": "08:00", "end": "23:00"},
            "x": {"start": "17:00", "end": "23:30"},
            "instagram": {"start": "19:00", "end": "23:00"},
        },
    },
    "content": {
        "posts_per_day": {"fa": 5, "en": 2},
        "hashtags": {"min": 0, "max": 3},
        "approval": {
            "mode": "initial",
            "initial_days": 14,
            "started_at": "",
            "min_quality_score": 7.5,
        },
        "similarity": {"threshold": 0.62, "compare_last": 30},
        "diversity": {
            "entity_cooldown_days": 5,
            "angle_cooldown_days": 30,
            "adjacent_same_type": False,
            "adjacent_same_entity": False,
        },
        "qc": {"min_score": 6.5, "rewrite_below": 7.0, "max_rewrites": 1, "grounding": True},
        # Optional LLM editorial/naturalness gate after deterministic QC
        # (falls back to an offline check when no provider or on errors).
        "editorial": {"enabled": False, "min_score": 6.5},
        # Owner input (#idea / #test / #note in the admin chat): optional LLM
        # polish that must preserve every number, date, link and name.
        "owner": {"polish": True, "max_chars": 4000},
    },
    "approval": {
        "initial_days": 14,
        "min_quality_score": 7.5,
    },
    "limits": {
        "max_posts_per_run": 4,
        "max_posts_per_platform_per_run": 2,
        "max_send_attempts": 3,
        "retry_base_minutes": 10,
        "retry_max_minutes": 120,
        "max_late_hours": 12,
        "admin_reply_chars": 3600,
    },
    "platforms": {
        "telegram": {
            "enabled": False,
            "token_env": "TELEGRAM_BOT_TOKEN",
            "channel_id": "",
            "base_url": "https://api.telegram.org/bot",
            "parse_mode": "HTML",
            "max_message_chars": 3800,
            "features": {"polls": True, "photos": True, "blockquote": True, "pre": True, "caption_limit": 1024, "album": True},
            "photo_fallback": True,
        },
        "bale": {
            "enabled": False,
            "token_env": "BALE_BOT_TOKEN",
            "channel_id": "",
            "base_url": "https://tapi.bale.ai/bot",
            "parse_mode": "HTML",
            "max_message_chars": 3800,
            "features": {"polls": False, "photos": True, "blockquote": False, "pre": True, "caption_limit": 1024, "album": False},
            "photo_fallback": True,
        },
        # Part 3 defaults are conservative and disabled; config.yaml carries
        # the documented, commented settings. Verify third-party API details
        # before enabling (see each adapter's module docstring).
        "eitaa": {
            "enabled": False,
            "token_env": "EITAA_BOT_TOKEN",
            "channel_id": "",
            "base_url": "https://eitaayar.ir/api/",
            "parse_mode": "HTML",
            "max_message_chars": 3500,
            "features": {"polls": False, "photos": False, "blockquote": False, "pre": False, "caption_limit": 1024, "album": False},
            "photo_fallback": True,
        },
        "rubika": {
            "enabled": False,
            "token_env": "RUBIKA_BOT_TOKEN",
            "channel_id": "",
            "base_url": "https://botapi.rubika.ir/v3/",
            "parse_mode": "HTML",
            "max_message_chars": 3500,
            "features": {"polls": False, "photos": False, "blockquote": False, "pre": False, "caption_limit": 1024, "album": False},
            "photo_fallback": True,
        },
        "x": {
            "enabled": False,
            "token_env": "X_API_TOKEN",
            "focus_language": "en",
            "base_url": "https://api.x.com/2",
            "max_message_chars": 280,
            "threads_enabled": True,
            "max_thread_parts": 4,
            "monthly_post_limit": 450,
        },
        "instagram": {
            "enabled": False,
            "token_env": "INSTAGRAM_ACCESS_TOKEN",
            "mode": "assisted",
            "base_url": "https://graph.facebook.com/v21.0",
            "image_base_url": "",
            "max_message_chars": 2200,
            "features": {"carousel": True, "max_carousel": 10},
        },
    },
    "admin": {
        "transport": "telegram",
        "chat_id": "",
        "token_env": "ADMIN_BOT_TOKEN",
        "allowed_user_ids": [],
        "update_limit": 50,
        "max_updates_per_run": 20,
        "auto_delete_webhook": True,
        "notes_limit": 20,
        "send_allowed_updates": False,
    },
    "publish": {
        "admin_poll": True,
        "healthcheck_every_hours": 6,
    },
    "geo_block": {
        "direct_assisted_when_marked": True,
        "max_packs_kept": 150,
    },
    "dashboard": {
        "enabled": True,
        "data_file": "data/lumina.enc.json",
        "pbkdf2_iterations": 250000,
        "history_days": 14,
        "posts_limit": 200,
        "reports_limit": 30,
        "repo": "",
        "branch": "main",
    },
    "reports": {
        "enabled": True,
        "weekly": True,
        "keep_days": 30,
        "max_files": 30,
        "chart_days": 30,
    },
    # -- Part 2: writer / sources / media ---------------------------------
    # Code defaults intentionally keep providers/feeds empty so offline unit
    # tests and minimal configs never hit the network by surprise. The shipped
    # config.yaml contains the real defaults.
    "llm": {
        "providers": [],
        "temperature": 0.7,
        "max_output_tokens": 1000,
        "timeout_seconds": 60,
        "max_requests_per_run": 8,
        "rate_limit_retries": 2,
        "rate_limit_max_wait_seconds": 75,
        "circuit_breaker_after": 2,
        "cache_enabled": True,
        "system_prompt_max_chars": 7160,
    },
    "sources": {
        "enabled": False,
        "fetch_timeout_seconds": 15,
        "max_items_per_feed": 8,
        "max_items_per_run": 20,
        "max_age_hours": 72,
        "extract_full_text": False,
        "max_extract_per_feed": 2,
        "trends_limit": 8,
        "user_agent": "LuminaBot/2.0 (RSS reader)",
        "feeds": [],
    },
    "writer": {
        "max_posts_per_run": 3,
        "lead_minutes": 15,
        "slot_round_minutes": 5,
        "source_excerpt_chars": 900,
        "recent_titles_in_prompt": 4,
        "recent_excerpt_chars": 160,
    },
    "media": {
        "enabled": True,
        "required": False,
        "default_template": "quote_card",
        "output_dir": "media/generated",
        "image_type": "png",
        "keep_days": 14,
        "browser_timeout_seconds": 30,
        "require_fonts": False,
    },
}


def expand_env(value: Any) -> Any:
    """Recursively expand ${VAR} / ${VAR:-default} in strings."""
    if isinstance(value, str):
        def replace(match: re.Match[str]) -> str:
            name, fallback = match.group(1), match.group(2)
            env_value = os.environ.get(name)
            if env_value is None or env_value == "":
                return fallback or ""
            return env_value
        return _ENV_RE.sub(replace, value)
    if isinstance(value, list):
        return [expand_env(item) for item in value]
    if isinstance(value, dict):
        return {key: expand_env(item) for key, item in value.items()}
    return value


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def project_root() -> Path:
    env_root = os.environ.get("LUMINA_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path(__file__).resolve().parents[1]


def default_config_data() -> dict[str, Any]:
    return copy.deepcopy(DEFAULTS)


class Config:
    """Read-only view over the merged configuration."""

    def __init__(self, data: dict[str, Any] | None = None, root: Path | None = None) -> None:
        self.root = Path(root) if root else project_root()
        merged = deep_merge(DEFAULTS, data or {})
        self.data = expand_env(merged)
        self._tz: ZoneInfo | None = None

    # -- generic access ---------------------------------------------------
    def get(self, dotted: str, default: Any = None) -> Any:
        current: Any = self.data
        for part in dotted.split("."):
            if not isinstance(current, dict) or part not in current:
                return default
            current = current[part]
        return default if current is None else current

    def get_int(self, dotted: str, default: int = 0) -> int:
        try:
            return int(self.get(dotted, default))
        except (TypeError, ValueError):
            return default

    def get_float(self, dotted: str, default: float = 0.0) -> float:
        try:
            return float(self.get(dotted, default))
        except (TypeError, ValueError):
            return default

    def get_bool(self, dotted: str, default: bool = False) -> bool:
        value = self.get(dotted, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)

    def get_list(self, dotted: str, default: list[Any] | None = None) -> list[Any]:
        value = self.get(dotted, default if default is not None else [])
        return list(value) if isinstance(value, (list, tuple)) else list(default or [])

    def get_dict(self, dotted: str, default: dict[str, Any] | None = None) -> dict[str, Any]:
        value = self.get(dotted, default if default is not None else {})
        return value if isinstance(value, dict) else dict(default or {})

    # -- secrets / environment --------------------------------------------
    @staticmethod
    def secret(env_name: str, default: str = "") -> str:
        if not env_name:
            return default
        value = os.environ.get(str(env_name).strip(), "").strip()
        return value or default

    @staticmethod
    def dry_run_env() -> bool:
        return os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on")

    # -- project ----------------------------------------------------------
    @property
    def name(self) -> str:
        return str(self.get("project.name", "Lumina"))

    @property
    def timezone_name(self) -> str:
        return str(self.get("project.timezone", "Asia/Tehran")).strip() or "Asia/Tehran"

    @property
    def tz(self) -> ZoneInfo:
        if self._tz is None:
            try:
                self._tz = ZoneInfo(self.timezone_name)
            except (ZoneInfoNotFoundError, ValueError):
                log.warning("Unknown timezone %r, falling back to UTC", self.timezone_name)
                self._tz = ZoneInfo("UTC")
        return self._tz

    def local_day(self, when: Any) -> str:
        """Tehran-local calendar day (YYYY-MM-DD) for a UTC datetime/ISO string."""
        from bot.utils import ensure_aware, parse_iso, utcnow

        stamp = parse_iso(when) or utcnow()
        return ensure_aware(stamp).astimezone(self.tz).date().isoformat()

    def path(self, name: str) -> Path:
        raw = self.get(f"paths.{name}")
        if not raw:
            raise ConfigError(f"Missing paths.{name} in config.yaml")
        path = Path(str(raw)).expanduser()
        return path if path.is_absolute() else (self.root / path)

    # -- platforms --------------------------------------------------------
    def platform_cfg(self, name: str) -> dict[str, Any]:
        value = self.get(f"platforms.{name}", {})
        return value if isinstance(value, dict) else {}

    def platform_names(self) -> list[str]:
        raw = self.get("platforms", {})
        names = [name for name in PLATFORM_ORDER if isinstance(raw, dict) and name in raw]
        if isinstance(raw, dict):
            names.extend(name for name in raw if name not in names)
        return names

    def enabled_platforms(self) -> list[str]:
        return [name for name in self.platform_names() if Config._as_bool(self.platform_cfg(name).get("enabled", False))]

    def platform_token_env(self, name: str) -> str:
        return str(self.platform_cfg(name).get("token_env") or "").strip()

    def platform_token(self, name: str) -> str:
        return self.secret(self.platform_token_env(name))

    def platform_channel_id(self, name: str) -> str:
        return str(self.platform_cfg(name).get("channel_id") or "").strip()

    @staticmethod
    def _as_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)

    # -- admin ------------------------------------------------------------
    def admin_chat_id(self) -> str:
        return str(self.get("admin.chat_id", "") or "").strip()

    def admin_transport(self) -> str:
        value = str(self.get("admin.transport", "telegram") or "telegram").strip().lower()
        return value if value in ("telegram", "bale") else "telegram"

    def admin_token(self) -> str:
        """ADMIN_BOT_TOKEN if set, otherwise the transport platform's bot token."""
        token = self.secret(str(self.get("admin.token_env", "ADMIN_BOT_TOKEN")))
        if token:
            return token
        transport = self.admin_transport()
        return self.platform_token(transport)

    # -- dry run ----------------------------------------------------------
    @staticmethod
    def is_ci() -> bool:
        return os.environ.get("GITHUB_ACTIONS", "").lower() == "true"


def load_config(path: str | Path | None = None, root: Path | None = None) -> Config:
    base = Path(root) if root else project_root()
    cfg_path = Path(path) if path else (base / "config.yaml")
    data: dict[str, Any] = {}
    if cfg_path.exists():
        try:
            loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise ConfigError(f"config.yaml is not valid YAML: {exc}") from exc
        if isinstance(loaded, dict):
            data = loaded
        elif loaded is not None:
            raise ConfigError("config.yaml must contain a YAML mapping at the top level")
    else:
        log.warning("config file %s not found, using code defaults", cfg_path)
    return Config(data, root=base)
