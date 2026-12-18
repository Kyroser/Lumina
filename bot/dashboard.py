"""Lumina Console (dashboard) builder.

The dashboard is a static site in docs/ served by GitHub Pages. Because Pages
is public, the data bundle is encrypted client-side-compatible:

    passphrase --PBKDF2-HMAC-SHA256(250k, salt)--> 256-bit key
    payload    --AES-256-GCM(nonce)-------------> ciphertext

The browser decrypts it with WebCrypto after the owner types the passphrase
(never stored in the repo, only in the DASHBOARD_PASSPHRASE GitHub secret).
The bundle intentionally contains NO tokens or secrets — encryption protects
your editorial data and schedule from the public, nothing more.

Export:  python -m bot dashboard export --out docs
"""

from __future__ import annotations

import base64
import json
import logging
import os
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from bot.approvals import approval_mode
from bot.config import Config
from bot.errors import ConfigError
from bot.platforms import PLANNED_PLATFORMS, PUBLISHERS
from bot.platforms.assisted import load_packs
from bot.queue import QueueStore
from bot.reports import growth_series, load_reports
from bot.scheduling import format_local_short
from bot.state import StateStore
from bot.tools_kb import ToolsKB
from bot.utils import ensure_aware, load_json, parse_iso, to_iso, truncate, utcnow

log = logging.getLogger(__name__)

STATIC_FILES = ("index.html", "styles.css", "crypto.js", "api.js", "app.js")
ENVELOPE_VERSION = 1
KDF_NAME = "PBKDF2-SHA256"


# ---------------------------------------------------------------------------
# Payload
# ---------------------------------------------------------------------------
def config_summary(cfg: Config) -> dict[str, Any]:
    """Non-secret configuration overview shown in the dashboard."""
    enabled = set(cfg.enabled_platforms())
    platforms: list[dict[str, Any]] = []
    for name in cfg.platform_names():
        pc = cfg.platform_cfg(name)
        platforms.append({
            "name": name,
            "enabled": name in enabled,
            "adapter_available": name in PUBLISHERS,
            "planned": PLANNED_PLATFORMS.get(name, ""),
            "parse_mode": pc.get("parse_mode", ""),
            "mode": str(pc.get("mode") or "").strip().lower(),
            "max_message_chars": pc.get("max_message_chars"),
            "features": dict(pc.get("features") or {}),
            "geo_block_enabled": bool((pc.get("geo_block") or {}).get("enabled", False)),
        })
    try:
        iterations = cfg.get_int("dashboard.pbkdf2_iterations", 250000)
    except (TypeError, ValueError):
        iterations = 250000
    angles = _load_angles(cfg)
    persona_path = cfg.path("persona")
    llm_providers: list[dict[str, Any]] = []
    for raw in cfg.get_list("llm.providers", []):
        if not isinstance(raw, dict) or not raw.get("name"):
            continue
        token_env = str(raw.get("token_env") or "").strip()
        try:
            daily_limit = max(0, int(raw.get("daily_limit", 0) or 0))
        except (TypeError, ValueError):
            daily_limit = 0
        llm_providers.append({
            "name": str(raw.get("name")).strip().lower(),
            "enabled": bool(raw.get("enabled", True)),
            "model": str(raw.get("model") or ""),
            "token_env": token_env,
            "token_configured": bool(Config.secret(token_env)) if token_env else False,
            "daily_limit": daily_limit,
        })
    feeds = [item for item in cfg.get_list("sources.feeds", []) if isinstance(item, dict)]
    return {
        "project": {
            "name": cfg.name,
            "timezone": cfg.timezone_name,
            "languages": cfg.get_list("project.languages", ["fa", "en"]),
        },
        "platforms": platforms,
        "admin": {
            "transport": cfg.admin_transport(),
            "chat_id_configured": bool(cfg.admin_chat_id()),
            "token_configured": bool(cfg.admin_token()),
        },
        "approval": {
            "mode": approval_mode(cfg),
            "initial_days": cfg.get_float("content.approval.initial_days", 14),
            "min_quality_score": cfg.get_float("content.approval.min_quality_score", 7.5),
            "started_at": str(cfg.get("content.approval.started_at") or ""),
        },
        "schedule": {
            "windows": cfg.get("schedule.windows", {}),
            "min_gap_minutes": cfg.get_int("schedule.min_gap_minutes", 45),
        },
        "content": {
            "posts_per_day": cfg.get("content.posts_per_day", {}),
            "hashtags": cfg.get("content.hashtags", {}),
            "qc": cfg.get("content.qc", {}),
        },
        "limits": {
            "max_posts_per_run": cfg.get_int("limits.max_posts_per_run", 4),
            "max_posts_per_platform_per_run": cfg.get_int("limits.max_posts_per_platform_per_run", 2),
            "max_send_attempts": cfg.get_int("limits.max_send_attempts", 3),
            "max_late_hours": cfg.get_float("limits.max_late_hours", 12),
            "x_monthly_post_limit": cfg.get_int("platforms.x.monthly_post_limit", 450),
            "x_threads_enabled": cfg.get_bool("platforms.x.threads_enabled", True),
            "x_max_thread_parts": cfg.get_int("platforms.x.max_thread_parts", 4),
        },
        "publish": {
            "admin_poll": cfg.get_bool("publish.admin_poll", True),
            "healthcheck_every_hours": cfg.get_float("publish.healthcheck_every_hours", 6),
        },
        "geo_block": {
            "direct_assisted_when_marked": cfg.get_bool("geo_block.direct_assisted_when_marked", True),
        },
        "dashboard": {
            "pbkdf2_iterations": iterations,
            "history_days": cfg.get_int("dashboard.history_days", 14),
        },
        "reports": {
            "enabled": cfg.get_bool("reports.enabled", True),
            "weekly": cfg.get_bool("reports.weekly", True),
            "keep_days": cfg.get_int("reports.keep_days", 30),
            "max_files": cfg.get_int("reports.max_files", 30),
            "chart_days": cfg.get_int("reports.chart_days", 30),
        },
        "writer": {
            "max_posts_per_run": cfg.get_int("writer.max_posts_per_run", 3),
            "lead_minutes": cfg.get_int("writer.lead_minutes", 15),
        },
        "llm": {
            "providers": llm_providers,
            "cache_enabled": cfg.get_bool("llm.cache_enabled", True),
            "max_requests_per_run": cfg.get_int("llm.max_requests_per_run", 8),
        },
        "sources": {
            "enabled": cfg.get_bool("sources.enabled", False),
            "feeds_configured": len(feeds),
            "feeds_enabled": sum(1 for item in feeds if item.get("enabled", True) and item.get("name")),
            "feeds": [
                {
                    "name": str(item.get("name") or ""),
                    "url": str(item.get("url") or ""),
                    "lang": str(item.get("lang") or item.get("language") or "fa"),
                    "enabled": bool(item.get("enabled", True)),
                    "category": str(item.get("category") or ""),
                }
                for item in feeds if item.get("name")
            ],
            "extract_full_text": cfg.get_bool("sources.extract_full_text", False),
            "max_age_hours": cfg.get_float("sources.max_age_hours", 72),
            "trends_limit": cfg.get_int("sources.trends_limit", 8),
        },
        "media": {
            "enabled": cfg.get_bool("media.enabled", True),
            "required": cfg.get_bool("media.required", False),
            "default_template": str(cfg.get("media.default_template") or "quote_card"),
            "output_dir": str(cfg.get("media.output_dir") or "media/generated"),
            "image_type": str(cfg.get("media.image_type") or "png"),
            "require_fonts": cfg.get_bool("media.require_fonts", False),
        },
        "editorial": {
            "angles_count": len(angles),
            "angles_fa": sum(1 for item in angles if str(item.get("lang") or "fa") == "fa"),
            "angles_en": sum(1 for item in angles if str(item.get("lang") or "fa") == "en"),
            "persona_configured": persona_path.exists() and persona_path.stat().st_size > 0,
        },
    }


def _dashboard_post(post: Any, state: StateStore, cfg: Config) -> dict[str, Any]:
    data = post.to_dict()
    data["status"] = post.summarize_status()
    data["is_live"] = post.is_live
    data["next_at"] = post.earliest_live_at
    data["pinned"] = int(post.priority or 0) >= 100
    local_map: dict[str, str] = {}
    for platform, variant in post.variants.items():
        local_map[platform] = format_local_short(cfg, variant.scheduled_at) if variant.scheduled_at else ""
    data["scheduled_local"] = local_map
    data["needs_verification"] = bool((post.quality or {}).get("needs_verification", False))
    return data


def _load_angles(cfg: Config) -> list[dict[str, Any]]:
    path = cfg.path("angles")
    try:
        raw = load_json(path, {}) if path.exists() else {}
    except (ValueError, OSError):
        raw = {}
    if isinstance(raw, dict) and isinstance(raw.get("angles"), list):
        return [item for item in raw["angles"] if isinstance(item, dict)]
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def _load_reports(cfg: Config, limit: int) -> list[dict[str, Any]]:
    return load_reports(cfg, limit=limit)


def build_dashboard_payload(
    cfg: Config,
    state: StateStore,
    queue: QueueStore,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = ensure_aware(now or utcnow())
    day = cfg.local_day(now)
    enabled = cfg.enabled_platforms()
    today = state.daily_counts(day)

    live_posts = sorted(
        (post for post in queue.posts if post.is_live),
        key=lambda post: (post.earliest_live_at or "9999", post.id),
    )
    cutoff = now - timedelta(days=max(1, cfg.get_int("dashboard.history_days", 14)))
    history_posts: list[tuple[str, Any]] = []
    for post in queue.posts:
        if post.is_live:
            continue
        stamp = parse_iso(post.updated_at) or parse_iso(post.created_at)
        if stamp is not None and stamp < cutoff:
            continue
        latest = max(stamp.timestamp() if stamp else 0.0, 0.0)
        history_posts.append((str(latest), post))
    history_posts.sort(key=lambda row: row[0], reverse=True)
    posts_limit = max(1, cfg.get_int("dashboard.posts_limit", 200))
    posts = [_dashboard_post(post, state, cfg) for post in live_posts]
    posts.extend(_dashboard_post(post, state, cfg) for _, post in history_posts)
    posts = posts[:posts_limit]

    platforms: list[dict[str, Any]] = []
    for name in cfg.platform_names():
        health = state.platform_health(name)
        nxt = queue.next_for_platform(name)
        next_info = None
        if nxt is not None:
            post, variant = nxt
            next_info = {
                "post_id": post.id,
                "title": truncate(post.title or post.id, 90),
                "at": variant.scheduled_at,
                "status": variant.status,
            }
        platforms.append({
            "name": name,
            "enabled": name in enabled,
            "adapter_available": name in PUBLISHERS,
            "planned": PLANNED_PLATFORMS.get(name, ""),
            "mode": str(cfg.platform_cfg(name).get("mode") or "").strip().lower(),
            "paused": state.is_platform_paused(name),
            "geo_blocked": state.is_geo_blocked(name),
            "health": {
                "status": str(health.get("status") or "unknown"),
                "ok": health.get("ok"),
                "checked_at": health.get("checked_at"),
                "message": str(health.get("message") or ""),
                "latency_ms": health.get("latency_ms"),
            },
            "next": next_info,
        })

    counts = {"awaiting_approval": 0, "needs_image": 0, "assisted": 0, "failed_today": 0}
    for post in queue.posts:
        for variant in post.variants.values():
            if variant.status == "awaiting_approval":
                counts["awaiting_approval"] += 1
            elif variant.status == "needs_image":
                counts["needs_image"] += 1
            elif variant.status == "assisted":
                counts["assisted"] += 1
    for metrics in (today.get("failed") or {}).values():
        counts["failed_today"] += int(metrics)

    kb = ToolsKB.load(cfg.path("tools"))
    tools = kb.for_dashboard(now)
    angles = _load_angles(cfg)
    reports_limit = cfg.get_int("dashboard.reports_limit", 30)
    quota_day = cfg.local_day(now)
    sources_daily = state.data.get("sources_daily") or {}
    sources_recent = {key: sources_daily[key] for key in sorted(sources_daily)[-7:]}
    llm_status: list[dict[str, Any]] = []
    for raw in cfg.get_list("llm.providers", []):
        if not isinstance(raw, dict) or not raw.get("name"):
            continue
        name = str(raw.get("name")).strip().lower()
        try:
            limit = max(0, int(raw.get("daily_limit", 0) or 0))
        except (TypeError, ValueError):
            limit = 0
        used = state.quota_used(name, quota_day)
        token_env = str(raw.get("token_env") or "").strip()
        llm_status.append({
            "name": name,
            "enabled": bool(raw.get("enabled", True)),
            "model": str(raw.get("model") or ""),
            "token_configured": bool(Config.secret(token_env)) if token_env else False,
            "daily_limit": limit,
            "used_today": used,
            "remaining_today": max(0, limit - used) if limit else None,
        })
    editor_log = state.data.get("editor_log") if isinstance(state.data.get("editor_log"), dict) else {}
    editor_recent = {key: editor_log[key] for key in sorted(editor_log)[-7:]}

    return {
        "schema_version": 1,
        "generated_at": to_iso(now),
        "timezone": cfg.timezone_name,
        "today": day,
        "overview": {
            "today": {
                "day": day,
                "published": today.get("published", {}),
                "failed": today.get("failed", {}),
                "skipped": today.get("skipped", {}),
                "assisted": today.get("assisted", {}),
                "planned": today.get("planned", {}),
            },
            "paused": state.paused,
            "paused_at": state.data.get("paused_at"),
            "platforms": platforms,
            "counts": counts,
            "last_publish_at": state.data.get("last_publish_at"),
            "last_healthcheck_at": state.data.get("last_healthcheck_at"),
            "admin": {
                "offset": state.get_admin_offset(),
                "last_update_at": state.data.get("admin_last_update_at"),
            },
            "quota": {"day": quota_day, "used": state.quota_day(quota_day)},
            "llm": llm_status,
            "plan": state.data.get("plan") if isinstance(state.data.get("plan"), dict) else {},
        },
        "posts": posts,
        "tools": {
            "tools": tools,
            "stale_after_days": kb.stale_days(),
            "updated_at": kb.data.get("updated_at"),
        },
        "angles": {
            "angles": angles,
            "proposed": [item for item in (state.data.get("proposed_angles") or []) if isinstance(item, dict)],
        },
        "assisted_packs": load_packs(cfg, limit=60),
        "reports": _load_reports(cfg, reports_limit),
        "report_meta": dict(state.data.get("reports") or {}) if isinstance(state.data.get("reports"), dict) else {},
        "growth_series": growth_series(
            state,
            limit=cfg.get_int("reports.chart_days", 30),
            end_day=day,
        ),
        "sources": {
            "health": state.data.get("sources_health") or {},
            "daily": sources_recent,
            "last_collect_at": state.data.get("last_collect_at"),
            "trending": state.data.get("trending") if isinstance(state.data.get("trending"), dict) else {},
        },
        "platform_usage": state.data.get("platform_usage") if isinstance(state.data.get("platform_usage"), dict) else {},
        "owner_inputs": [item for item in (state.data.get("owner_inputs") or []) if isinstance(item, dict)],
        "editor_log": editor_recent,
        "growth": state.data.get("growth") or {},
        "notes": state.recent_notes(30),
        "command_log": (state.data.get("dashboard_command_log") or [])[-30:],
        "platform_events": (state.data.get("platform_events") or [])[-40:],
        "config_summary": config_summary(cfg),
    }


# ---------------------------------------------------------------------------
# Encryption (format shared with dashboard/crypto.js)
# ---------------------------------------------------------------------------
def _b64encode(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64decode(text: str) -> bytes:
    return base64.b64decode(str(text).encode("ascii"))


def _derive_key(passphrase: str, salt: bytes, iterations: int) -> bytes:
    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    except ImportError as exc:  # pragma: no cover - dependency guard
        raise ConfigError("The 'cryptography' package is required for dashboard encryption (pip install cryptography)") from exc
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=int(iterations))
    return kdf.derive(str(passphrase).encode("utf-8"))


def encrypt_bundle(payload: dict[str, Any], passphrase: str, iterations: int | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """Encrypt a JSON payload with PBKDF2-SHA256 + AES-256-GCM.

    Envelope: {v, kdf, iterations, salt(b64), iv(b64), ciphertext(b64), generated_at}
    """
    if not passphrase:
        raise ConfigError("An empty passphrase is not allowed for dashboard encryption")
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:  # pragma: no cover - dependency guard
        raise ConfigError("The 'cryptography' package is required for dashboard encryption (pip install cryptography)") from exc
    iterations = int(iterations if iterations is not None else 250000)
    if iterations < 10_000:
        raise ConfigError("dashboard.pbkdf2_iterations must be at least 10000")
    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = _derive_key(passphrase, salt, iterations)
    plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, None)
    return {
        "v": ENVELOPE_VERSION,
        "kdf": KDF_NAME,
        "iterations": iterations,
        "salt": _b64encode(salt),
        "iv": _b64encode(nonce),
        "ciphertext": _b64encode(ciphertext),
        "generated_at": str(payload.get("generated_at") or to_iso(now or utcnow())),
    }


def decrypt_bundle(envelope: dict[str, Any], passphrase: str) -> dict[str, Any]:
    """Decrypt an envelope (used by tests / local verification)."""
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:  # pragma: no cover
        raise ConfigError("The 'cryptography' package is required for dashboard encryption") from exc
    if not isinstance(envelope, dict) or int(envelope.get("v") or 0) != ENVELOPE_VERSION:
        raise ConfigError("Unsupported dashboard bundle version")
    if envelope.get("kdf") != KDF_NAME:
        raise ConfigError("Unsupported KDF in dashboard bundle")
    try:
        salt = _b64decode(envelope["salt"])
        nonce = _b64decode(envelope["iv"])
        ciphertext = _b64decode(envelope["ciphertext"])
        iterations = int(envelope["iterations"])
    except (KeyError, ValueError, TypeError) as exc:
        raise ConfigError("Malformed dashboard bundle") from exc
    key = _derive_key(passphrase, salt, iterations)
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, None)
    except InvalidTag as exc:
        raise ConfigError("Wrong passphrase or corrupted dashboard bundle") from exc
    data = json.loads(plaintext.decode("utf-8"))
    if not isinstance(data, dict):
        raise ConfigError("Dashboard bundle payload is not an object")
    return data


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------
def export_dashboard(
    cfg: Config,
    out_dir: str | Path | None = None,
    *,
    passphrase: str | None = None,
    static_only: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Copy the static dashboard into docs/ and write the encrypted bundle."""
    src = cfg.path("dashboard_src")
    out = Path(out_dir) if out_dir else cfg.path("dashboard_out")
    out.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for filename in STATIC_FILES:
        source = src / filename
        if not source.exists():
            raise ConfigError(f"Dashboard source file is missing: {source}")
        shutil.copyfile(source, out / filename)
        copied.append(filename)
    (out / ".nojekyll").write_text("", encoding="utf-8")

    repo = str(cfg.get("dashboard.repo") or os.environ.get("GITHUB_REPOSITORY", "") or "").strip()
    branch = str(cfg.get("dashboard.branch") or "main").strip() or "main"
    bundle_rel = "data/lumina.enc.json"
    public_config = {
        "repo": repo,
        "branch": branch,
        "bundle": bundle_rel,
        "commands_dir": "data/commands",
    }
    (out / "config.json").write_text(json.dumps(public_config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    copied.append("config.json")
    result: dict[str, Any] = {"out": str(out), "static_only": bool(static_only), "files": copied, "repo": repo, "branch": branch}

    if static_only:
        return result

    secret = passphrase if passphrase is not None else os.environ.get("DASHBOARD_PASSPHRASE", "")
    if not secret:
        raise ConfigError(
            "DASHBOARD_PASSPHRASE is not set. Add it as a GitHub secret (and export it locally) "
            "or pass --passphrase for a local test build."
        )
    state = StateStore.load(cfg.path("state"))
    queue = QueueStore.load(cfg.path("queue"))
    payload = build_dashboard_payload(cfg, state, queue, now=now)
    iterations = cfg.get_int("dashboard.pbkdf2_iterations", 250000)
    envelope = encrypt_bundle(payload, secret, iterations, now=now)
    bundle_path = out / bundle_rel
    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    bundle_path.write_text(json.dumps(envelope, ensure_ascii=False) + "\n", encoding="utf-8")
    result.update({
        "bundle": str(bundle_path),
        "bundle_bytes": bundle_path.stat().st_size,
        "generated_at": payload.get("generated_at"),
        "posts": len(payload.get("posts", [])),
        "iterations": iterations,
    })
    return result
