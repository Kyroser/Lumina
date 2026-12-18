"""The post queue (data/queue.json) with schema migrations.

Schema history:
  v1  legacy flat list (one platform per item):
      {id, platform?, status: pending|published|..., title, body, scheduled_at,
       source_url, credit, message_id}
  v2  multi-platform: {schema_version: 2, posts: [Post, ...]}
      where every Post contains variants {platform: Variant}.

Loading a v1 file converts each flat item into a Post with one Variant.
"""

from __future__ import annotations

import copy
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from bot.models import (
    LIVE_STATUSES,
    STATUS_ASSISTED,
    STATUS_AWAITING_APPROVAL,
    STATUS_FAILED,
    STATUS_NEEDS_IMAGE,
    STATUS_PUBLISHED,
    STATUS_QUEUED,
    STATUS_SKIPPED,
    Post,
    Variant,
    new_post_id,
    text_to_blocks,
)
from bot.utils import atomic_write_json, ensure_aware, load_json, parse_iso, to_iso, utcnow

log = logging.getLogger(__name__)

QUEUE_SCHEMA_VERSION = 2

LEGACY_STATUS_MAP = {
    "pending": STATUS_QUEUED,
    "queued": STATUS_QUEUED,
    "needs_image": STATUS_NEEDS_IMAGE,
    "awaiting_approval": STATUS_AWAITING_APPROVAL,
    "published": STATUS_PUBLISHED,
    "failed": STATUS_FAILED,
    "skipped": STATUS_SKIPPED,
    "assisted": STATUS_ASSISTED,
}


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------
def _legacy_item_to_post_dict(item: dict[str, Any]) -> dict[str, Any]:
    """Convert one old flat v1 item (or pass through an already-v2 item)."""
    if isinstance(item.get("variants"), dict) and item["variants"]:
        return item

    platform = str(item.get("platform") or "telegram").strip().lower() or "telegram"
    raw_status = str(item.get("status") or "pending").strip().lower()
    status = LEGACY_STATUS_MAP.get(raw_status, STATUS_QUEUED)
    body = str(item.get("body") or item.get("text") or "")
    blocks = item.get("body_blocks") if isinstance(item.get("body_blocks"), list) else text_to_blocks(body)
    hashtags = item.get("hashtags")
    if isinstance(hashtags, str):
        hashtags = [part for part in hashtags.split() if part.startswith("#")]
    quality: dict[str, Any] = {}
    if isinstance(item.get("quality"), dict):
        quality = item["quality"]
    elif item.get("score") is not None:
        try:
            quality = {"score": float(item["score"])}
        except (TypeError, ValueError):
            quality = {}
    entities = item.get("entities")
    if not isinstance(entities, list):
        entities = [item["entity"]] if item.get("entity") else []
    post_id = str(item.get("id") or new_post_id())
    created = item.get("created_at") or to_iso(utcnow())
    variant = {
        "platform": platform,
        "status": status,
        "scheduled_at": item.get("scheduled_at"),
        "attempts": item.get("attempts") or 0,
        "last_error": str(item.get("last_error") or ""),
        "external_id": str(item.get("message_id") or item.get("external_id") or ""),
        "published_at": item.get("published_at"),
    }
    return {
        "id": post_id,
        "language": item.get("language") or "fa",
        "type": item.get("type") or item.get("kind") or "tool_of_day",
        "angle": str(item.get("angle") or item.get("angle_id") or ""),
        "entities": [str(entity) for entity in entities],
        "title": str(item.get("title") or item.get("hook_title") or ""),
        "body_blocks": blocks,
        "facts": item.get("facts") if isinstance(item.get("facts"), list) else [],
        "media": item.get("media") if isinstance(item.get("media"), list) else [],
        "hashtags": [str(tag) for tag in hashtags] if isinstance(hashtags, list) else [],
        "cta": item.get("cta") if isinstance(item.get("cta"), dict) else None,
        "source": {
            "title": str(item.get("source_title") or ""),
            "url": str(item.get("source_url") or ""),
            "publisher": str(item.get("credit") or ""),
        },
        "quality": quality,
        "priority": int(item.get("priority") or 0) if str(item.get("priority") or "0").lstrip("-").isdigit() else 0,
        "breaking": bool(item.get("breaking", False)),
        "origin": str(item.get("origin") or "legacy"),
        "variants": {platform: variant},
        "created_at": created,
        "updated_at": item.get("updated_at") or created,
    }


def migrate_queue(raw: Any) -> dict[str, Any]:
    """Upgrade any older queue shape to schema v2. Never mutates the input."""
    if isinstance(raw, list):
        items, version = raw, 0
    elif isinstance(raw, dict):
        items = raw.get("posts") if isinstance(raw.get("posts"), list) else (raw.get("queue") if isinstance(raw.get("queue"), list) else [])
        try:
            version = int(raw.get("schema_version") or 0)
        except (TypeError, ValueError):
            version = 0
    else:
        items, version = [], 0

    if version >= QUEUE_SCHEMA_VERSION:
        return {"schema_version": version, "posts": copy.deepcopy(items), "updated_at": raw.get("updated_at") if isinstance(raw, dict) else None}

    upgraded: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, dict):
            upgraded.append(_legacy_item_to_post_dict(copy.deepcopy(item)))
    return {"schema_version": QUEUE_SCHEMA_VERSION, "posts": upgraded, "updated_at": raw.get("updated_at") if isinstance(raw, dict) else None}


# ---------------------------------------------------------------------------
# QueueStore
# ---------------------------------------------------------------------------
class QueueStore:
    def __init__(self, path: Path, posts: list[Post] | None = None) -> None:
        self.path = Path(path)
        self.posts: list[Post] = list(posts or [])

    # -- persistence ------------------------------------------------------
    @classmethod
    def load(cls, path: Path) -> "QueueStore":
        path = Path(path)
        posts: list[Post] = []
        if path.exists():
            try:
                raw = load_json(path, None)
                migrated = migrate_queue(raw)
                for item in migrated.get("posts", []):
                    if not isinstance(item, dict):
                        continue
                    try:
                        posts.append(Post.from_dict(item))
                    except (TypeError, ValueError) as exc:
                        log.warning("Skipping malformed queue post: %s", exc)
            except (ValueError, OSError) as exc:
                log.error("Could not read queue %s: %s", path, exc)
        return cls(path, posts)

    def save(self) -> None:
        def sort_key(post: Post) -> tuple[int, str, str]:
            live_at = post.earliest_live_at if post.is_live else None
            return (0 if post.is_live else 1, live_at or "9999", post.created_at)

        ordered = sorted(self.posts, key=sort_key)
        atomic_write_json(self.path, {
            "schema_version": QUEUE_SCHEMA_VERSION,
            "updated_at": to_iso(utcnow()),
            "posts": [post.to_dict() for post in ordered],
        })

    # -- queries ----------------------------------------------------------
    def find(self, post_id: str) -> Post | None:
        """Exact id, or a unique id prefix (what the admin bot accepts)."""
        raw = str(post_id or "").strip()
        if not raw:
            return None
        for post in self.posts:
            if post.id == raw:
                return post
        matches = [post for post in self.posts if post.id.startswith(raw)]
        return matches[0] if len(matches) == 1 else None

    def live(self) -> list[Post]:
        return [post for post in self.posts if post.is_live]

    def get_variant(self, post: Post, platform: str) -> Variant | None:
        return post.variants.get(str(platform or "").strip().lower())

    def find_variant(self, post_id: str, platform: str) -> tuple[Post, Variant] | None:
        post = self.find(post_id)
        if not post:
            return None
        variant = self.get_variant(post, platform)
        return (post, variant) if variant else None

    def queued_variants(self, now: datetime | None = None, platform: str | None = None) -> list[tuple[Post, Variant]]:
        """Due variants ready to publish, best candidate first.

        Order: breaking posts first, then higher priority (pinned), then
        oldest scheduled time.
        """
        now = ensure_aware(now or utcnow())
        result: list[tuple[Post, Variant, datetime]] = []
        for post in self.posts:
            for variant in post.variants.values():
                if variant.status != STATUS_QUEUED:
                    continue
                if platform and variant.platform != platform:
                    continue
                scheduled = parse_iso(variant.scheduled_at)
                if scheduled is None or scheduled > now:
                    continue
                next_attempt = parse_iso(variant.next_attempt_at)
                if next_attempt is not None and next_attempt > now:
                    continue
                result.append((post, variant, scheduled))
        result.sort(key=lambda row: (not row[0].breaking, -row[0].priority, row[2], row[0].id))
        return [(post, variant) for post, variant, _ in result]

    def upcoming(self, limit: int = 20) -> list[tuple[Post, Variant]]:
        rows: list[tuple[str, str, Post, Variant]] = []
        for post in self.posts:
            for variant in post.variants.values():
                if variant.is_auto:
                    rows.append((variant.scheduled_at or "9999", post.id, post, variant))
        rows.sort(key=lambda row: (row[0], row[1]))
        return [(post, variant) for _, _, post, variant in rows[: max(1, int(limit))]]

    def next_for_platform(self, platform: str) -> tuple[Post, Variant] | None:
        candidates = [
            (variant.scheduled_at or "9999", post.id, post, variant)
            for post in self.posts
            for variant in post.variants.values()
            if variant.platform == platform and variant.is_auto
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda row: (row[0], row[1]))
        _, _, post, variant = candidates[0]
        return post, variant

    # -- mutations --------------------------------------------------------
    def add(self, post: Post) -> Post:
        if any(existing.id == post.id for existing in self.posts):
            raise ValueError(f"Duplicate post id: {post.id}")
        self.posts.append(post)
        return post

    def add_variant(self, post_id: str, variant: Variant) -> Variant | None:
        post = self.find(post_id)
        if not post:
            return None
        post.variants[variant.platform] = variant
        post.touch()
        return variant

    def _set_status(self, post: Post, variant: Variant, status: str, now: datetime | None = None) -> None:
        variant.status = status
        post.touch(now)

    def mark_published(
        self,
        post_id: str,
        platform: str,
        external_id: str,
        now: datetime | None = None,
        *,
        meta: dict[str, Any] | None = None,
        published_url: str = "",
    ) -> tuple[Post, Variant] | None:
        found = self.find_variant(post_id, platform)
        if not found:
            return None
        post, variant = found
        now = now or utcnow()
        variant.status = STATUS_PUBLISHED
        variant.published_at = to_iso(now)
        variant.external_id = str(external_id or "")
        variant.published_url = str(published_url or "")
        variant.last_error = ""
        variant.error_kind = ""
        variant.next_attempt_at = None
        if meta:
            variant.meta.update(meta)
        self._set_status(post, variant, STATUS_PUBLISHED, now)
        return post, variant

    def register_failure(
        self,
        post_id: str,
        platform: str,
        error: str,
        error_kind: str,
        now: datetime | None = None,
        *,
        retryable: bool = False,
        max_attempts: int = 3,
        retry_base_minutes: int = 10,
        retry_max_minutes: int = 120,
    ) -> str:
        """Record a failed send. Returns 'retry' (still queued) or 'failed'."""
        found = self.find_variant(post_id, platform)
        if not found:
            return "failed"
        post, variant = found
        now = now or utcnow()
        variant.attempts = int(variant.attempts or 0) + 1
        variant.last_error = str(error)[:500]
        variant.error_kind = str(error_kind or "")
        if retryable and variant.attempts < max(1, int(max_attempts)):
            delay = min(int(retry_max_minutes), int(retry_base_minutes) * (2 ** (variant.attempts - 1)))
            variant.next_attempt_at = to_iso(ensure_aware(now) + timedelta(minutes=max(1, delay)))
            post.touch(now)
            return "retry"
        variant.status = STATUS_FAILED
        variant.next_attempt_at = None
        post.touch(now)
        return "failed"

    def mark_assisted(
        self,
        post_id: str,
        platform: str,
        pack_id: str,
        reason: str,
        now: datetime | None = None,
        *,
        error_kind: str = "geo_blocked",
    ) -> tuple[Post, Variant] | None:
        """Platform could not be reached or runs in assisted mode: a manual pack was made."""
        found = self.find_variant(post_id, platform)
        if not found:
            return None
        post, variant = found
        now = now or utcnow()
        variant.status = STATUS_ASSISTED
        variant.assisted_pack_id = str(pack_id or "")
        variant.error_kind = str(error_kind or "geo_blocked")
        variant.last_error = str(reason)[:500]
        variant.next_attempt_at = None
        variant.meta["assisted_at"] = to_iso(now)
        variant.meta["assisted_kind"] = variant.error_kind
        post.touch(now)
        return post, variant

    def skip_variant(self, post: Post, variant: Variant, reason: str = "skipped", now: datetime | None = None) -> bool:
        if not variant.is_live:
            return False
        variant.status = STATUS_SKIPPED
        variant.last_error = str(reason or "skipped")[:400]
        variant.next_attempt_at = None
        post.touch(now)
        return True

    def skip(self, post_id: str, platform: str | None = None, reason: str = "admin skip", now: datetime | None = None) -> int:
        post = self.find(post_id)
        if not post:
            return 0
        count = 0
        for variant in post.variants.values():
            if platform and variant.platform != platform:
                continue
            if self.skip_variant(post, variant, reason, now):
                count += 1
        return count

    def approve(self, post_id: str, platform: str | None = None, *, by: str = "admin", now: datetime | None = None) -> int:
        post = self.find(post_id)
        if not post:
            return 0
        count = 0
        for variant in post.variants.values():
            if platform and variant.platform != platform:
                continue
            if variant.status == STATUS_AWAITING_APPROVAL:
                variant.status = STATUS_QUEUED
                variant.approved_by = by
                variant.next_attempt_at = None
                count += 1
        if count:
            post.touch(now)
        return count

    def reschedule(self, post_id: str, at_iso: str, platform: str | None = None, now: datetime | None = None) -> int:
        post = self.find(post_id)
        if not post:
            return 0
        count = 0
        for variant in post.variants.values():
            if platform and variant.platform != platform:
                continue
            if variant.is_live:
                variant.scheduled_at = at_iso
                variant.next_attempt_at = None
                count += 1
        if count:
            post.touch(now)
        return count

    def publish_now(self, post_id: str, platform: str | None = None, now: datetime | None = None) -> dict[str, int]:
        """Schedule live variants for immediate publishing.

        awaiting_approval becomes approved; needs_image is left for the image
        (Part 2 media pipeline / admin photo) and reported back.
        """
        post = self.find(post_id)
        if not post:
            return {"scheduled": 0, "needs_image": 0}
        now = now or utcnow()
        scheduled = 0
        needs_image = 0
        for variant in post.variants.values():
            if platform and variant.platform != platform:
                continue
            if not variant.is_live:
                continue
            if variant.status == STATUS_NEEDS_IMAGE:
                needs_image += 1
                continue
            if variant.status == STATUS_AWAITING_APPROVAL:
                variant.approved_by = "admin"
            variant.status = STATUS_QUEUED
            variant.scheduled_at = to_iso(now)
            variant.next_attempt_at = None
            scheduled += 1
        if scheduled or needs_image:
            post.touch(now)
        return {"scheduled": scheduled, "needs_image": needs_image}

    def edit_text(self, post_id: str, text: str, platform: str | None = None, now: datetime | None = None) -> bool:
        """Replace the text of a post.

        * platform given: only that variant's native text override changes.
        * no platform: the canonical body changes and live variants drop their
          text overrides so every queued platform shows the new text.
        """
        post = self.find(post_id)
        cleaned = str(text or "").strip()
        if not post or not cleaned:
            return False
        if platform:
            variant = post.variants.get(platform)
            if not variant:
                return False
            variant.text = cleaned
        else:
            post.body_blocks = text_to_blocks(cleaned)
            for variant in post.variants.values():
                if variant.is_live:
                    variant.text = ""
        post.touch(now)
        return True

    def pin(self, post_id: str, now: datetime | None = None) -> int:
        post = self.find(post_id)
        if not post:
            return 0
        post.priority = max(100, int(post.priority or 0) + 1)
        post.touch(now)
        return post.priority

    def prune(self, now: datetime | None = None, keep_days: int = 14) -> int:
        """Drop terminal posts older than keep_days; live posts always stay."""
        now = ensure_aware(now or utcnow())
        cutoff = now - timedelta(days=max(1, int(keep_days)))
        kept: list[Post] = []
        removed = 0
        for post in self.posts:
            if post.is_live:
                kept.append(post)
                continue
            stamps = [parse_iso(variant.published_at) for variant in post.variants.values()]
            stamps = [stamp for stamp in stamps if stamp is not None]
            latest = max(stamps) if stamps else parse_iso(post.updated_at) or parse_iso(post.created_at)
            if latest is not None and latest < cutoff:
                removed += 1
                continue
            kept.append(post)
        self.posts = kept
        return removed

    def status_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for post in self.posts:
            for variant in post.variants.values():
                counts[variant.status] = counts.get(variant.status, 0) + 1
        return counts

    def clone_posts(self) -> list[Post]:
        return [Post.from_dict(copy.deepcopy(post.to_dict())) for post in self.posts]
