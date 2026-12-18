"""Assisted mode: a ready-to-paste pack for platforms the runner cannot reach.

When a platform is geo-blocked from GitHub Actions (typical for Iranian
services on foreign IPs), the post is not lost. The pipeline:

  1. marks that platform's variant as ``assisted`` (status in the queue),
  2. saves a JSON pack in data/assisted/ (text + media list + reason),
  3. sends the same text to the admin chat so it can be copied into the app.

The dashboard also lists every assisted pack under "صف". Once the admin posts
it manually, /skip or the dashboard "منتشر شد (دستی)" action closes the item
(handled by the regular skip command, see bot/admin/service.py).
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from bot.config import Config
from bot.errors import PlatformError
from bot.models import Post, Variant, effective_media, effective_title, new_pack_id
from bot.platforms.rules import format_x_for_platform, normalize_platform, platform_requires_media, platform_text
from bot.utils import atomic_write_json, load_json, to_iso, truncate, utcnow

log = logging.getLogger(__name__)

PACK_SCHEMA_VERSION = 1

INSTRUCTIONS_FA = (
    "این متن آماده‌ی انتشار دستی است. آن را کپی کن و همراه با فایل‌های رسانه‌ای "
    "(اگر وجود دارد) در پلتفرم مقصد منتشر کن. بعد از انتشار، در ربات ادمین "
    "/skip شناسه پلتفرم را بفرست یا در داشبورد «منتشر شد» را بزن."
)

PLATFORM_INSTRUCTIONS_FA = {
    "instagram": (
        "این کپشن آمادهٔ انتشار دستی در اینستاگرام است. حتماً تصویر/کاروسل را از "
        "مسیر رسانه‌ای همین بسته پیوست کن (اینستاگرام بدون تصویر منتشر نمی‌شود) و "
        "کپشن را کپی کن. لینک‌ها در کپشن قابل کلیک نیستند؛ لینک را در بایو بگذار. "
        "بعد از انتشار /skip شناسه پلتفرم را بفرست یا در داشبورد «منتشر شد» را بزن."
    ),
    "x": (
        "این متن آمادهٔ انتشار دستی در X است (حداکثر ۲۸۰ کاراکتر برای هر توییت؛ "
        "لینک‌ها ۲۳ کاراکتر حساب می‌شوند). اگر بخش‌های ترد جدا شده‌اند، آن‌ها را به "
        "ترتیب به‌صورت پاسخ زنجیره‌ای منتشر کن. تصاویر بسته را در صورت نیاز جدا "
        "پیوست کن. بعد از انتشار /skip شناسه پلتفرم را بفرست یا در داشبورد «منتشر شد» "
        "را بزن."
    ),
    "eitaa": (
        "این متن آمادهٔ انتشار دستی در ایتاست. متن را کپی کن و رسانه‌های بسته را در "
        "صورت نیاز پیوست کن. بعد از انتشار /skip شناسه پلتفرم را بفرست یا در داشبورد "
        "«منتشر شد» را بزن."
    ),
    "rubika": (
        "این متن آمادهٔ انتشار دستی در روبیکاست. متن را کپی کن و رسانه‌های بسته را در "
        "صورت نیاز پیوست کن. بعد از انتشار /skip شناسه پلتفرم را بفرست یا در داشبورد "
        "«منتشر شد» را بزن."
    ),
}


def instructions_for(platform: str) -> str:
    return PLATFORM_INSTRUCTIONS_FA.get(normalize_platform(platform), INSTRUCTIONS_FA)


def build_pack(
    cfg: Config,
    post: Post,
    variant: Variant,
    platform: str,
    *,
    now: datetime | None = None,
    reason: str = "",
) -> dict[str, Any]:
    now = now or utcnow()
    name = normalize_platform(platform)
    thread_parts: list[str] = []
    if name == "x":
        thread_parts, warnings = format_x_for_platform(cfg, post, variant)
        text = "\n\n— — —\n\n".join(thread_parts)
    else:
        text, warnings = platform_text(cfg, name, post, variant)
    media: list[dict[str, Any]] = []
    for item in effective_media(post, variant):
        if not isinstance(item, dict):
            continue
        media.append({
            "kind": str(item.get("kind") or "image"),
            "path": str(item.get("path") or ""),
            "url": str(item.get("url") or ""),
            "alt": str(item.get("alt") or ""),
        })
    return {
        "schema_version": PACK_SCHEMA_VERSION,
        "id": new_pack_id(name, post.id),
        "platform": name,
        "post_id": post.id,
        "language": post.language,
        "type": post.type,
        "title": effective_title(post, variant),
        "text": text,
        "thread_parts": list(thread_parts),
        "warnings": list(warnings),
        "media": media,
        "media_required": platform_requires_media(name),
        "source_url": str((post.source or {}).get("url") or ""),
        "reason": str(reason or "platform unreachable from the runner (possible geo-block)")[:500],
        "created_at": to_iso(now),
        "notified": False,
        "instructions_fa": instructions_for(name),
    }


def pack_path(cfg: Config, pack_id: str) -> Path:
    safe = "".join(ch for ch in str(pack_id) if ch.isalnum() or ch in ("_", "-"))
    return cfg.path("assisted_dir") / f"{safe}.json"


def save_pack(cfg: Config, pack: dict[str, Any]) -> Path:
    path = pack_path(cfg, str(pack.get("id") or "pack"))
    atomic_write_json(path, pack)
    return path


def admin_pack_message(cfg: Config, pack: dict[str, Any]) -> str:
    """Plain-text message for the admin chat (no HTML -> safe on any bot API)."""
    limit = cfg.get_int("limits.admin_reply_chars", 3600)
    header = [
        f"🟡 آماده‌ی انتشار دستی — {pack.get('platform')}",
        f"🆔 {pack.get('post_id')}",
        f"دلیل: {truncate(pack.get('reason') or '', 160)}",
    ]
    media = pack.get("media") or []
    if pack.get("media_required"):
        header.append("🖼 رسانه الزامی است؛ فایل را از data/assisted همین بسته پیوست کن")
    if media:
        paths = [str(item.get("path") or item.get("url") or "").strip() for item in media if isinstance(item, dict)]
        paths = [path for path in paths if path]
        if paths:
            header.append("🖼 رسانه: " + "، ".join(paths[:10]))
    header.append("— — —")
    prefix = "\n".join(header) + "\n\n"
    body = str(pack.get("text") or "")
    tail = "\n\n— — —\nپس از انتشار دستی: /skip " + str(pack.get("post_id")) + " " + str(pack.get("platform"))
    budget = max(200, limit - len(prefix) - len(tail))
    return prefix + truncate(body, budget) + tail


def send_pack_to_admin(cfg: Config, admin_client: Any, pack: dict[str, Any], *, dry_run: bool = False) -> bool:
    chat_id = cfg.admin_chat_id()
    if dry_run or admin_client is None or not chat_id:
        return False
    try:
        admin_client.call("sendMessage", {
            "chat_id": chat_id,
            "text": admin_pack_message(cfg, pack),
            "disable_web_page_preview": True,
        }, retry=True)
        return True
    except PlatformError as exc:
        log.warning("Could not send assisted pack %s to admin chat: %s", pack.get("id"), exc)
        return False


def create_assisted_pack(
    cfg: Config,
    post: Post,
    variant: Variant,
    platform: str,
    *,
    now: datetime | None = None,
    reason: str = "",
    admin_client: Any = None,
    dry_run: bool = False,
    notify: bool = True,
) -> dict[str, Any]:
    now = now or utcnow()
    pack = build_pack(cfg, post, variant, platform, now=now, reason=reason)
    if dry_run:
        pack["notified"] = False
        return pack
    save_pack(cfg, pack)
    if notify and admin_client is not None:
        ok = send_pack_to_admin(cfg, admin_client, pack, dry_run=dry_run)
        pack["notified"] = bool(ok)
        save_pack(cfg, pack)
    prune_packs(cfg)
    return pack


def load_packs(cfg: Config, limit: int = 100) -> list[dict[str, Any]]:
    directory = cfg.path("assisted_dir")
    if not directory.exists():
        return []
    packs: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            raw = load_json(path, None)
        except (ValueError, OSError) as exc:
            log.warning("Skipping unreadable assisted pack %s: %s", path.name, exc)
            continue
        if isinstance(raw, dict):
            raw.setdefault("id", path.stem)
            packs.append(raw)
    packs.sort(key=lambda pack: str(pack.get("created_at") or ""), reverse=True)
    return packs[: max(1, int(limit))]


def prune_packs(cfg: Config, keep: int | None = None) -> int:
    directory = cfg.path("assisted_dir")
    if not directory.exists():
        return 0
    keep = max(1, int(keep if keep is not None else cfg.get_int("geo_block.max_packs_kept", 150)))
    files = sorted(directory.glob("*.json"), key=lambda path: path.name)
    removed = 0
    while len(files) > keep:
        oldest = files.pop(0)
        try:
            oldest.unlink()
            removed += 1
        except OSError:
            break
    return removed
