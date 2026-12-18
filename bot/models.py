"""Platform-agnostic content model.

A ``Post`` is one editorial item in one language. Each platform it should go
to has a ``Variant`` (same story, platform-native text/media/schedule). The
queue stores exactly these two dataclasses; publishers receive them and never
mutate them (the pipeline updates the queue from the publisher's result).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from bot.utils import parse_iso, short_hash, to_iso, utcnow

# -- variant lifecycle -------------------------------------------------------
STATUS_QUEUED = "queued"
STATUS_NEEDS_IMAGE = "needs_image"
STATUS_AWAITING_APPROVAL = "awaiting_approval"
STATUS_PUBLISHED = "published"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"
STATUS_ASSISTED = "assisted"

VARIANT_STATUSES = (
    STATUS_QUEUED,
    STATUS_NEEDS_IMAGE,
    STATUS_AWAITING_APPROVAL,
    STATUS_PUBLISHED,
    STATUS_FAILED,
    STATUS_SKIPPED,
    STATUS_ASSISTED,
)
# Statuses the automated publisher will eventually send by itself.
AUTO_STATUSES = {STATUS_QUEUED, STATUS_NEEDS_IMAGE, STATUS_AWAITING_APPROVAL}
# "Live" = needs attention / still in the queue. assisted (waiting for the
# admin to post it manually) stays live until /skip closes it, so it is never
# silently pruned and the dashboard keeps listing it.
LIVE_STATUSES = {STATUS_QUEUED, STATUS_NEEDS_IMAGE, STATUS_AWAITING_APPROVAL, STATUS_ASSISTED}
TERMINAL_STATUSES = {STATUS_PUBLISHED, STATUS_FAILED, STATUS_SKIPPED}

# Body block kinds understood by the renderer.
BLOCK_KINDS = ("paragraph", "heading", "list", "code", "quote", "poll")

LANGUAGES = ("fa", "en")


def new_post_id(now: datetime | None = None) -> str:
    """Short, sortable, collision-safe id like ``p_20261216_ab12cd``."""
    stamp = (now or utcnow()).strftime("%Y%m%d")
    return f"p_{stamp}_{short_hash('post', to_iso(now or utcnow()), length=6)}"


def new_pack_id(platform: str, post_id: str) -> str:
    return f"asst_{platform}_{post_id}"


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item).strip()]
    return []


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _as_dict_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, (list, tuple)):
        return []
    return [dict(item) for item in value if isinstance(item, dict)]


@dataclass
class Variant:
    """One platform's copy of a post."""

    platform: str
    status: str = STATUS_QUEUED
    scheduled_at: str | None = None
    # Optional platform-specific overrides. Empty/None means "inherit post".
    title: str = ""
    text: str = ""                      # full native text override, plain text
    hashtags: list[str] | None = None
    cta: dict[str, Any] | None = None
    media: list[dict[str, Any]] | None = None
    # Delivery bookkeeping
    attempts: int = 0
    next_attempt_at: str | None = None
    last_error: str = ""
    error_kind: str = ""
    external_id: str = ""
    published_at: str | None = None
    published_url: str = ""
    assisted_pack_id: str = ""
    approved_by: str = ""               # "admin" | "auto" | ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "status": self.status,
            "scheduled_at": self.scheduled_at,
            "title": self.title,
            "text": self.text,
            "hashtags": self.hashtags,
            "cta": self.cta,
            "media": self.media,
            "attempts": self.attempts,
            "next_attempt_at": self.next_attempt_at,
            "last_error": self.last_error,
            "error_kind": self.error_kind,
            "external_id": self.external_id,
            "published_at": self.published_at,
            "published_url": self.published_url,
            "assisted_pack_id": self.assisted_pack_id,
            "approved_by": self.approved_by,
            "meta": self.meta,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], platform: str = "") -> "Variant":
        status = str(data.get("status") or STATUS_QUEUED)
        if status not in VARIANT_STATUSES:
            status = STATUS_QUEUED
        scheduled = parse_iso(data.get("scheduled_at"))
        next_attempt = parse_iso(data.get("next_attempt_at"))
        published = parse_iso(data.get("published_at"))

        def _optional_str_list(value: Any) -> list[str] | None:
            if value is None:
                return None
            return _as_str_list(value)

        def _optional_media(value: Any) -> list[dict[str, Any]] | None:
            if value is None:
                return None
            return _as_dict_list(value)

        try:
            attempts = max(0, int(data.get("attempts") or 0))
        except (TypeError, ValueError):
            attempts = 0
        return cls(
            platform=str(data.get("platform") or platform or "").strip().lower(),
            status=status,
            scheduled_at=to_iso(scheduled) if scheduled else None,
            title=str(data.get("title") or ""),
            text=str(data.get("text") or ""),
            hashtags=_optional_str_list(data.get("hashtags")),
            cta=_as_dict(data.get("cta")) if data.get("cta") is not None else None,
            media=_optional_media(data.get("media")),
            attempts=attempts,
            next_attempt_at=to_iso(next_attempt) if next_attempt else None,
            last_error=str(data.get("last_error") or ""),
            error_kind=str(data.get("error_kind") or ""),
            external_id=str(data.get("external_id") or ""),
            published_at=to_iso(published) if published else None,
            published_url=str(data.get("published_url") or ""),
            assisted_pack_id=str(data.get("assisted_pack_id") or ""),
            approved_by=str(data.get("approved_by") or ""),
            meta=_as_dict(data.get("meta")),
        )

    # -- conveniences -----------------------------------------------------
    @property
    def is_live(self) -> bool:
        return self.status in LIVE_STATUSES

    @property
    def is_auto(self) -> bool:
        """Will the automated publisher send this variant by itself?"""
        return self.status in AUTO_STATUSES

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES


@dataclass
class Post:
    """One editorial post, independent of any platform."""

    id: str
    language: str = "fa"
    type: str = "tool_of_day"
    angle: str = ""
    entities: list[str] = field(default_factory=list)
    title: str = ""
    body_blocks: list[dict[str, Any]] = field(default_factory=list)
    facts: list[dict[str, Any]] = field(default_factory=list)
    media: list[dict[str, Any]] = field(default_factory=list)
    hashtags: list[str] = field(default_factory=list)
    cta: dict[str, Any] | None = None
    source: dict[str, Any] = field(default_factory=dict)
    sources: list[dict[str, Any]] = field(default_factory=list)
    quality: dict[str, Any] = field(default_factory=dict)
    priority: int = 0
    breaking: bool = False
    origin: str = "pipeline"            # pipeline | manual | owner
    editorial_note: str = ""
    variants: dict[str, Variant] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""

    def __post_init__(self) -> None:
        now_iso = to_iso(utcnow())
        if not self.created_at:
            self.created_at = now_iso
        if not self.updated_at:
            self.updated_at = self.created_at
        self.language = self.language if self.language in LANGUAGES else "fa"
        self.id = str(self.id or new_post_id())
        self.entities = _as_str_list(self.entities)
        self.hashtags = _as_str_list(self.hashtags)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "language": self.language,
            "type": self.type,
            "angle": self.angle,
            "entities": self.entities,
            "title": self.title,
            "body_blocks": self.body_blocks,
            "facts": self.facts,
            "media": self.media,
            "hashtags": self.hashtags,
            "cta": self.cta,
            "source": self.source,
            "sources": self.sources,
            "quality": self.quality,
            "priority": self.priority,
            "breaking": self.breaking,
            "origin": self.origin,
            "editorial_note": self.editorial_note,
            "variants": {name: variant.to_dict() for name, variant in self.variants.items()},
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Post":
        variants_raw = data.get("variants") if isinstance(data.get("variants"), dict) else {}
        variants: dict[str, Variant] = {}
        for platform, raw in variants_raw.items():
            if isinstance(raw, dict):
                variant = Variant.from_dict(raw, platform=str(platform))
                if variant.platform:
                    variants[variant.platform] = variant
        created = parse_iso(data.get("created_at"))
        updated = parse_iso(data.get("updated_at"))
        try:
            priority = int(data.get("priority") or 0)
        except (TypeError, ValueError):
            priority = 0
        language = str(data.get("language") or "fa").strip().lower()
        post = cls(
            id=str(data.get("id") or new_post_id()),
            language=language if language in LANGUAGES else "fa",
            type=str(data.get("type") or "tool_of_day"),
            angle=str(data.get("angle") or ""),
            entities=_as_str_list(data.get("entities")),
            title=str(data.get("title") or ""),
            body_blocks=_as_dict_list(data.get("body_blocks")),
            facts=_as_dict_list(data.get("facts")),
            media=_as_dict_list(data.get("media")),
            hashtags=_as_str_list(data.get("hashtags")),
            cta=_as_dict(data.get("cta")) if data.get("cta") is not None else None,
            source=_as_dict(data.get("source")),
            sources=_as_dict_list(data.get("sources")),
            quality=_as_dict(data.get("quality")),
            priority=priority,
            breaking=bool(data.get("breaking", False)),
            origin=str(data.get("origin") or "pipeline"),
            editorial_note=str(data.get("editorial_note") or ""),
            variants=variants,
            created_at=to_iso(created) if created else "",
            updated_at=to_iso(updated) if updated else "",
        )
        return post

    # -- derived helpers --------------------------------------------------
    @property
    def live_variants(self) -> list[Variant]:
        return [variant for variant in self.variants.values() if variant.is_live]

    @property
    def is_live(self) -> bool:
        return any(variant.is_live for variant in self.variants.values())

    @property
    def earliest_live_at(self) -> str | None:
        stamps = [variant.scheduled_at for variant in self.variants.values() if variant.is_live and variant.scheduled_at]
        return min(stamps) if stamps else None

    @property
    def next_scheduled_at(self) -> str | None:
        return self.earliest_live_at

    def summarize_status(self) -> str:
        statuses = [variant.status for variant in self.variants.values()]
        if not statuses:
            return "draft"
        if STATUS_NEEDS_IMAGE in statuses:
            return STATUS_NEEDS_IMAGE
        if STATUS_AWAITING_APPROVAL in statuses:
            return STATUS_AWAITING_APPROVAL
        if STATUS_QUEUED in statuses:
            return STATUS_QUEUED
        if STATUS_ASSISTED in statuses:
            return STATUS_ASSISTED
        if STATUS_PUBLISHED in statuses:
            return STATUS_PUBLISHED
        if STATUS_FAILED in statuses:
            return STATUS_FAILED
        return STATUS_SKIPPED

    def touch(self, when: datetime | None = None) -> None:
        self.updated_at = to_iso(when or utcnow())


# ---------------------------------------------------------------------------
# Effective content helpers (variant overrides fall back to the post)
# ---------------------------------------------------------------------------
def effective_title(post: Post, variant: Variant | None = None) -> str:
    if variant is not None and variant.title.strip():
        return variant.title.strip()
    return post.title.strip()


def effective_text_override(post: Post, variant: Variant | None = None) -> str:
    if variant is not None and variant.text.strip():
        return variant.text.strip()
    return ""


def effective_hashtags(post: Post, variant: Variant | None = None) -> list[str]:
    if variant is not None and variant.hashtags is not None:
        return list(variant.hashtags)
    return list(post.hashtags)


def effective_cta(post: Post, variant: Variant | None = None) -> dict[str, Any] | None:
    if variant is not None and variant.cta is not None:
        return variant.cta or None
    return post.cta or None


def effective_media(post: Post, variant: Variant | None = None) -> list[dict[str, Any]]:
    if variant is not None and variant.media is not None:
        return list(variant.media)
    return list(post.media)


def effective_blocks(post: Post, variant: Variant | None = None) -> list[dict[str, Any]]:
    """Blocks to render: a variant text override becomes plain paragraphs."""
    override = effective_text_override(post, variant)
    if override:
        return text_to_blocks(override)
    return list(post.body_blocks)


def text_to_blocks(text: str) -> list[dict[str, Any]]:
    """Split plain text on blank lines into paragraph blocks."""
    blocks: list[dict[str, Any]] = []
    current: list[str] = []
    for line in str(text or "").replace("\r\n", "\n").split("\n"):
        if line.strip():
            current.append(line.rstrip())
        elif current:
            blocks.append({"kind": "paragraph", "text": "\n".join(current)})
            current = []
    if current:
        blocks.append({"kind": "paragraph", "text": "\n".join(current)})
    return blocks
