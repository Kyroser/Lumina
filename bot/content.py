"""Content pipeline (Part 2): collect -> pick angle -> generate -> QC/rewrite
-> render brand card -> enqueue with planned slots.

Entry points:
  run_content_pipeline(cfg, ...) -> ContentSummary    (CLI ``content run``)
  load_angles(cfg) / select_angle(...)                (library + picker)
  run_collect(cfg, ...)                               (CLI ``collect``)

Failure isolation: one feed, one LLM provider, one bad draft or one failed
image never stops the rest of the run. Nothing is queued if QC rejects a
draft. In dry-run no state/queue/media files are written and no LLM/quota is
spent; an honest offline draft is used for preview unless tests inject fakes.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from bot.approvals import initial_variant_status
from bot.config import Config
from bot.errors import LLMError
from bot.llm import LLMResult, LLMService
from bot.media import prune_generated_media, render_post_media
from bot.models import (
    BLOCK_KINDS,
    LANGUAGES,
    STATUS_AWAITING_APPROVAL,
    STATUS_NEEDS_IMAGE,
    Post,
    Variant,
    new_post_id,
)
from bot.planner import plan_slots, record_plan
from bot.platforms import PUBLISHERS
from bot.platforms.rules import platform_accepts_language
from bot.qc import (
    accept_report,
    apply_report,
    body_plain_text,
    evaluate_post,
    full_text_for_similarity,
    issue_summary,
    load_banned_rules,
    needs_rewrite,
    normalize_fa,
    select_cta,
)
from bot.queue import QueueStore
from bot.sources import CollectionSummary, SourceItem, collect_sources
from bot.state import StateStore
from bot.tools_kb import ToolsKB
from bot.utils import (
    ensure_aware,
    short_hash,
    normalize_ws,
    parse_iso,
    stable_hash,
    to_iso,
    truncate,
    utcnow,
)

log = logging.getLogger(__name__)

POST_TYPES = ("tool_of_day", "tutorial", "short_tip", "explainer", "comparison", "guide", "news", "challenge")


# ---------------------------------------------------------------------------
# Angle library
# ---------------------------------------------------------------------------
@dataclass
class Angle:
    id: str
    label: str
    lang: str
    type_hint: str
    text: str
    tags: list[str] = field(default_factory=list)
    needs_source: bool = False
    media_hint: str = "quote_card"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse_angle(raw: dict[str, Any]) -> Angle | None:
    angle_id = str(raw.get("id") or "").strip()
    if not angle_id:
        return None
    lang = str(raw.get("lang") or raw.get("language") or "fa").strip().lower()
    if lang not in LANGUAGES:
        lang = "fa"
    type_hint = str(raw.get("type_hint") or raw.get("type") or "short_tip").strip().lower()
    if type_hint not in POST_TYPES:
        type_hint = "short_tip"
    tags = raw.get("tags") if isinstance(raw.get("tags"), list) else []
    raw_needs = raw.get("needs_source")
    needs_source = bool(raw_needs) if raw_needs is not None else type_hint == "news"
    return Angle(
        id=angle_id,
        label=str(raw.get("label") or angle_id).strip(),
        lang=lang,
        type_hint=type_hint,
        text=str(raw.get("text") or raw.get("description") or raw.get("label") or "").strip(),
        tags=[str(tag).strip().lower() for tag in tags if str(tag).strip()],
        needs_source=needs_source,
        media_hint=str(raw.get("media_hint") or "quote_card").strip() or "quote_card",
    )


def load_angles(cfg: Config) -> list[Angle]:
    path = Path(cfg.path("angles"))
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("Could not read angles file %s: %s", path, exc)
        return []
    items = raw.get("angles") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    angles: list[Angle] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        angle = _parse_angle(item)
        if angle and angle.id not in seen:
            seen.add(angle.id)
            angles.append(angle)
    return angles


def _last_post(queue: QueueStore | None) -> Post | None:
    if queue is None or not queue.posts:
        return None
    live = [post for post in queue.posts if post.is_live]
    candidates = live or list(queue.posts)
    candidates.sort(key=lambda post: (post.earliest_live_at or post.created_at or "", post.id))
    return candidates[-1]


def _used_today_types(queue: QueueStore | None, day: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    if queue is None:
        return counts
    for post in queue.posts:
        if post.type:
            counts[post.type] = counts.get(post.type, 0) + 1
    return counts


def select_angle(
    cfg: Config,
    state: StateStore,
    angles: list[Angle],
    language: str,
    *,
    queue: QueueStore | None = None,
    today: date | None = None,
    reserved: Iterable[str] | None = None,
    source_available: bool = False,
    day: str = "",
) -> tuple[Angle | None, list[str]]:
    """Pick an angle obeying cooldowns/adjacency; return (angle, warnings)."""
    warnings: list[str] = []
    reserved_set = set(reserved or [])
    today = today or date.today()
    day = day or today.isoformat()
    angle_days = max(1, cfg.get_int("content.diversity.angle_cooldown_days", 30))
    live_angles = {
        str(post.angle).strip().lower()
        for post in (queue.posts if queue is not None else [])
        if post.is_live and post.angle
    }
    live_angles |= {str(item).strip().lower() for item in reserved_set}
    last = _last_post(queue)
    adjacent_type = cfg.get_bool("content.diversity.adjacent_same_type", False)
    adjacent_entity = cfg.get_bool("content.diversity.adjacent_same_entity", False)
    type_counts = _used_today_types(queue, day)

    base = [angle for angle in angles if angle.lang == language and angle.id not in reserved_set]
    base = [angle for angle in base if (not angle.needs_source) or source_available]
    if not base:
        return None, warnings
    # Do not burn another cycle on an angle that already failed QC today. Keep the
    # rejected angles as a last-resort pool so a quiet day still produces a post.
    rejected_today: set[str] = set()
    logs = state.data.get("editor_log") if isinstance(state.data.get("editor_log"), dict) else {}
    day_log = logs.get(day) if isinstance(logs.get(day), dict) else {}
    for item in day_log.get("rejected") or []:
        if isinstance(item, dict) and item.get("angle"):
            rejected_today.add(str(item["angle"]).strip().lower())
    if rejected_today:
        base = [angle for angle in base if angle.id.lower() not in rejected_today] or base

    def adjacency_ok(angle: Angle) -> bool:
        if last is None:
            return True
        if adjacent_type and last.type == angle.type_hint:
            return False
        if adjacent_entity and last.entities:
            # Angles do not declare entities; the LLM may still reuse one. Type adjacency is enforced here;
            # entity adjacency is enforced in QC after generation.
            return True
        return True

    fresh: list[Angle] = []
    for angle in base:
        if angle.id.lower() in live_angles:
            continue
        if state.angle_used_within(angle.id, angle_days, today):
            continue
        if not adjacency_ok(angle):
            continue
        fresh.append(angle)

    if fresh:
        def rank(angle: Angle) -> tuple[Any, ...]:
            return (
                type_counts.get(angle.type_hint, 0),
                -len(angle.tags),
                stable_hash(day, language, len(reserved_set), angle.id),
            )
        fresh.sort(key=rank)
        return fresh[0], warnings

    # Relax: type adjacency first, then cooldown (oldest used angle first).
    relaxed_type = [angle for angle in base if angle.id.lower() not in live_angles and state.angle_used_within(angle.id, angle_days, today)] or base
    usage = state.data.get("angle_usage") if isinstance(state.data.get("angle_usage"), dict) else {}

    def relaxed_rank(angle: Angle) -> tuple[Any, ...]:
        if adjacent_type and last is not None and last.type == angle.type_hint:
            type_penalty = 1
        else:
            type_penalty = 0
        last_used = str(usage.get(angle.id.lower()) or "0000-00-00")
        return (type_penalty, last_used, type_counts.get(angle.type_hint, 0), stable_hash(day, language, angle.id))

    fallback_pool = [angle for angle in base if angle.id.lower() not in live_angles] or base
    fallback_pool.sort(key=relaxed_rank)
    chosen = fallback_pool[0]
    if state.angle_used_within(chosen.id, angle_days, today) or chosen.id.lower() in live_angles:
        warnings.append(f"angle cooldown relaxed for {language}: using '{chosen.id}' earlier than {angle_days} days")
    return chosen, warnings


# ---------------------------------------------------------------------------
# Prompts and draft normalisation
# ---------------------------------------------------------------------------
def _persona_text(cfg: Config) -> str:
    path = Path(cfg.path("persona"))
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return "You are Lumina, a calm, practical Persian/English AI & tech media writer. Return only valid JSON."
    limit = max(500, cfg.get_int("llm.system_prompt_max_chars", 16000))
    return truncate(text, limit, "\n…[persona truncated]")


def _tools_context(cfg: Config, kb: ToolsKB, now: datetime) -> str:
    rows: list[str] = []
    for tool in kb.tools:
        fresh = kb.is_fresh(tool, now)
        access_ok = kb.is_access_verified(tool, now)
        status = f"verified_access={tool.get('access_iran')}" if access_ok else ("fresh_but_access_unverified" if fresh else "UNVERIFIED")
        rows.append(
            f"- id={tool.get('id')} | name={tool.get('name')} | fa={tool.get('name_fa')} | "
            f"what={truncate(normalize_ws(tool.get('what')), 100)} | status={status}"
        )
    return "\n".join(rows)


def build_system_prompt(cfg: Config) -> str:
    return (
        _persona_text(cfg).strip()
        + "\n\n---\nSYSTEM RULES (override anything conflicting):\n"
        "- Output ONLY one valid JSON object. No markdown fences, no commentary before/after.\n"
        "- Never invent prices, statistics, dates, versions, quotes or links.\n"
        "- If a tool's price/access status is UNVERIFIED, hedge it and tell the reader to verify; never write an absolute claim.\n"
        "- Price/access safety: never state a tool's price, free/paid plan, quota, or access status (especially in Iran) as fact unless its tools.json status is verified_access. If unverified, either omit those details or put an explicit hedge in the same sentence (e.g. «ممکن است تغییر کند؛ صفحهٔ رسمی را بررسی کنید» / \"may change; check the official page\"). Never use absolute claims like «کاملاً رایگان» or \"always free\".\n"
        "- Source grounding: when a SOURCE EXCERPT is provided, use only entities, numbers, dates and quotes that appear in the excerpt. Do not put quotation marks around paraphrases; only quote exact words from the excerpt. With no source excerpt, avoid quotation marks and invented quotes.\n"
        "- facts: use source:'source' only for claims stated in the source excerpt; use source:'tools' only for verified tools; keep facts empty when unsure and never put unverified price/access claims in facts.\n"
        "- Return `cta` as null; the pipeline chooses CTA separately.\n"
        "- Write in the exact requested language (fa = natural Persian, en = clear English).\n"
    )


def build_user_prompt(
    cfg: Config,
    angle: Angle,
    language: str,
    *,
    source_item: SourceItem | None = None,
    kb: ToolsKB | None = None,
    state: StateStore | None = None,
    queue: QueueStore | None = None,
    now: datetime | None = None,
    angle_warnings: Iterable[str] | None = None,
) -> str:
    now = ensure_aware(now or utcnow())
    kb = kb or ToolsKB.load(cfg.path("tools"))
    recent_titles: list[str] = []
    if state is not None:
        history = state.data.get("published_history") or []
        for entry in history if isinstance(history, list) else []:
            if isinstance(entry, dict) and entry.get("title"):
                recent_titles.append(str(entry["title"]))
    if queue is not None:
        for post in queue.posts:
            if post.title:
                recent_titles.append(post.title)
    recent_titles = recent_titles[-max(1, cfg.get_int("writer.recent_titles_in_prompt", 8)):]
    recent_titles_block = "\n".join(f"- {truncate(title, 130)}" for title in recent_titles) or "- (none yet)"
    recent_entities: list[str] = []
    if state is not None:
        entity_days = max(1, cfg.get_int("content.diversity.entity_cooldown_days", 5))
        today = date.fromisoformat(cfg.local_day(now))
        cooldowns = state.data.get("entity_cooldowns") if isinstance(state.data.get("entity_cooldowns"), dict) else {}
        for entity, raw_day in cooldowns.items():
            try:
                used = date.fromisoformat(str(raw_day)[:10])
            except ValueError:
                continue
            if (today - used).days < entity_days:
                recent_entities.append(str(entity))
    entities_block = ", ".join(recent_entities[:20]) or "(none)"

    lines = [
        "Write ONE social media post for Lumina.",
        f"Language: {language} ({'Persian' if language == 'fa' else 'English'}).",
        f"Post type (type_hint): {angle.type_hint}",
        f"Angle id (must be returned unchanged): {angle.id}",
        f"Angle label: {angle.label}",
        f"Angle brief: {angle.text}",
        f"Angle tags: {', '.join(angle.tags) or '(none)'}",
        "",
        "Required JSON keys: title, type, entities, angle, body_blocks, facts, hashtags, cta, editorial_note.",
        "- body_blocks: 2-6 blocks; each {kind: paragraph|heading|list|quote|code|poll, ...}. list needs 2-5 items; quote has text (optional attribution).",
        "- facts: list of {claim, source}; source is 'source' (only when a source excerpt is provided), 'tools' (only if the tool is verified above), 'internal' (only non-factual notes), or a URL. Empty list is fine for evergreen tips.",
        "- hashtags: 0-3 tags starting with #.",
        "- cta: MUST be null.",
        "- editorial_note: short note for the admin, or empty string.",
        "",
        "Recent post titles to avoid repeating (vary the opening and structure):",
        recent_titles_block,
        f"Recently used entities to avoid if possible: {entities_block}",
        "",
    ]
    if source_item is not None:
        excerpt = source_item.text[: max(500, cfg.get_int("writer.source_excerpt_chars", 4000))]
        lines.extend([
            "SOURCE EXCERPT (use only facts supported by this; paraphrase, never copy sentences):",
            f"Title: {source_item.title}",
            f"Publisher: {source_item.publisher}",
            f"URL: {source_item.url}",
            f"Published at: {source_item.published_at or 'unknown'}",
            "Excerpt:",
            excerpt or "(no excerpt available; stay general and cite the source only for what the title states)",
            "Facts from this excerpt must use source: \"source\".",
            "",
        ])
    else:
        lines.extend([
            "No news source is attached. Write an evergreen practical post and do NOT invent news, dates, versions or links.",
            "facts may be empty or internal; do not use source: \"source\".",
            "",
        ])
    lines.extend([
        "TOOLS KNOWLEDGE BASE (use only for tool mentions; never state price/access for UNVERIFIED tools as fact):",
        _tools_context(cfg, kb, now),
        "",
    ])
    if angle_warnings:
        lines.append("Editorial warnings: " + "; ".join(angle_warnings))
    lines.extend([
        "Before returning, silently check:",
        "- The title contains no prices, free/paid plan names, access claims, dates, or quoted phrases.",
        "- Every tool price/access sentence is hedged or omitted while its tools.json status is UNVERIFIED.",
        "- Every entity, number, date, and quotation mark is supported by the SOURCE EXCERPT (when present).",
        "- facts use only allowed sources and contain no unverified price/access claims.",
        "Return the JSON object now.",
    ])
    return "\n".join(lines)


def build_rewrite_prompt(
    cfg: Config,
    base_prompt: str,
    draft: dict[str, Any],
    report: dict[str, Any],
    angle: Angle,
    language: str,
    attempt: int,
) -> str:
    return (
        base_prompt
        + "\n\n---\nREWRITE REQUEST (attempt "
        + str(attempt)
        + "):\nThe previous draft failed QC. Rewrite the whole post, keeping the same angle and language, and fix every high/medium issue below.\n"
        + "QC score: "
        + str(report.get("score"))
        + "\nIssues:\n"
        + issue_summary(report, limit=10)
        + "\nPrevious draft JSON:\n"
        + json.dumps(draft, ensure_ascii=False)[:6000]
        + "\n\nReturn ONLY the complete revised JSON object with the same schema. cta must be null."
    )


def _clean_hashtag(raw: str, max_tags: int) -> str:
    tag = normalize_ws(str(raw or "")).replace(" ", "_")
    tag = tag.lstrip("#").strip("_")
    tag = re.sub(r"[^\w\u0600-\u06FF#]", "", tag, flags=re.UNICODE)
    if not tag:
        return ""
    return "#" + tag[:48]


def _normalize_blocks(raw_blocks: Any) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    if not isinstance(raw_blocks, list):
        return blocks
    for item in raw_blocks[:14]:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "paragraph").strip().lower()
        if kind not in BLOCK_KINDS:
            continue
        if kind == "list":
            items = [normalize_ws(str(value)) for value in (item.get("items") or []) if normalize_ws(str(value))][:10]
            if len(items) >= 2:
                blocks.append({"kind": "list", "items": items, "ordered": bool(item.get("ordered", False))})
        elif kind == "poll":
            options = [normalize_ws(str(value)) for value in (item.get("options") or []) if normalize_ws(str(value))][:10]
            question = normalize_ws(str(item.get("question") or ""))
            if question and len(options) >= 2:
                block: dict[str, Any] = {"kind": "poll", "question": question, "options": options}
                if str(item.get("type") or "").lower() == "quiz":
                    block["type"] = "quiz"
                    try:
                        block["correct_option_id"] = int(item.get("correct_option_id"))
                    except (TypeError, ValueError):
                        block.pop("type", None)
                blocks.append(block)
        else:
            text = normalize_ws(str(item.get("text") or ""))
            if not text:
                continue
            block = {"kind": kind, "text": text[:3000]}
            if kind == "quote":
                attribution = normalize_ws(str(item.get("attribution") or ""))
                if attribution:
                    block["attribution"] = attribution[:160]
            blocks.append(block)
    return blocks


def normalize_draft(
    draft: Any,
    *,
    cfg: Config,
    angle: Angle,
    language: str,
    source_item: SourceItem | None,
) -> dict[str, Any]:
    if not isinstance(draft, dict):
        raise LLMError("draft is not a JSON object")
    title = normalize_ws(str(draft.get("title") or ""))
    if not title:
        raise LLMError("draft has no title")
    title = title[:180]
    type_hint = str(draft.get("type") or angle.type_hint).strip().lower()
    if type_hint not in POST_TYPES:
        type_hint = angle.type_hint
    entities_raw = draft.get("entities") if isinstance(draft.get("entities"), list) else []
    entities: list[str] = []
    for entity in entities_raw[:6]:
        cleaned = normalize_ws(str(entity))[:80]
        if cleaned and cleaned.lower() not in {item.lower() for item in entities}:
            entities.append(cleaned)
    blocks = _normalize_blocks(draft.get("body_blocks"))
    if not blocks:
        raise LLMError("draft has no usable body_blocks")
    facts: list[dict[str, Any]] = []
    for fact in draft.get("facts") if isinstance(draft.get("facts"), list) else []:
        if not isinstance(fact, dict):
            continue
        claim = normalize_ws(str(fact.get("claim") or ""))[:400]
        source = normalize_ws(str(fact.get("source") or ""))[:300]
        if claim and source:
            facts.append({"claim": claim, "source": source})
        if len(facts) >= 8:
            break
    max_tags = max(0, cfg.get_int("content.hashtags.max", 3))
    raw_tags = draft.get("hashtags")
    if isinstance(raw_tags, str):
        raw_tags = raw_tags.split()
    tags: list[str] = []
    for raw_tag in raw_tags if isinstance(raw_tags, list) else []:
        tag = _clean_hashtag(str(raw_tag), max_tags)
        if tag and tag.lower() not in {existing.lower() for existing in tags}:
            tags.append(tag)
        if len(tags) >= max_tags:
            break
    source_dict: dict[str, Any] = {}
    if source_item is not None:
        source_dict = {"url": source_item.url, "title": source_item.title, "publisher": source_item.publisher}
        excerpt_limit = max(500, cfg.get_int("writer.source_excerpt_chars", 4000))
        excerpt = source_item.text.strip()[:excerpt_limit]
        if excerpt:
            source_dict["excerpt"] = excerpt
    return {
        "title": title,
        "type": type_hint,
        "entities": entities,
        "angle": angle.id,
        "body_blocks": blocks,
        "facts": facts,
        "hashtags": tags,
        "cta": None,
        "source": source_dict,
        "editorial_note": normalize_ws(str(draft.get("editorial_note") or ""))[:500],
    }


def offline_draft(angle: Angle, language: str, source_item: SourceItem | None = None) -> dict[str, Any]:
    """Honest dry-run draft built without any LLM call."""
    source_dict: dict[str, Any] = {}
    if source_item is not None:
        source_dict = {
            "url": source_item.url,
            "title": source_item.title,
            "publisher": source_item.publisher,
        }
        excerpt = source_item.text.strip()
        if excerpt:
            source_dict["excerpt"] = excerpt[:4000]
    if language == "fa":
        if source_item is not None:
            title = truncate(f"منبع تازه: {source_item.title}", 110)
            body = [
                {"kind": "paragraph", "text": truncate(source_item.summary or source_item.title, 500)},
                {"kind": "paragraph", "text": "این پیش‌نویس آزمایشی (dry-run) بدون فراخوانی مدل هوش مصنوعی و بر اساس خلاصهٔ منبع ساخته شده است. برای انتشار واقعی باید بازنویسی و بازبینی شود."},
            ]
            facts = [{"claim": truncate(source_item.title, 200), "source": "source"}]
        else:
            title = truncate(angle.label, 110)
            body = [
                {"kind": "paragraph", "text": angle.text},
                {"kind": "paragraph", "text": "این پیش‌نویس آزمایشی (dry-run) بدون فراخوانی مدل هوش مصنوعی ساخته شده است؛ متن نهایی باید با پرامپت اصلی تولید و از QC عبور کند."},
            ]
            facts = []
        note = "پیش‌نویس آزمایشی dry-run؛ بدون فراخوانی مدل هوش مصنوعی."
        tags = ["#هوش_مصنوعی"]
    else:
        if source_item is not None:
            title = truncate(f"New source: {source_item.title}", 110)
            body = [
                {"kind": "paragraph", "text": truncate(source_item.summary or source_item.title, 500)},
                {"kind": "paragraph", "text": "This is an offline dry-run draft built without calling an LLM. A real run must generate and review the final post."},
            ]
            facts = [{"claim": truncate(source_item.title, 200), "source": "source"}]
        else:
            title = truncate(angle.label, 110)
            body = [
                {"kind": "paragraph", "text": angle.text},
                {"kind": "paragraph", "text": "This is an offline dry-run draft built without calling an LLM. A real run must generate and review the final post."},
            ]
            facts = []
        note = "Offline dry-run draft; no LLM call was made."
        tags = ["#AI"]
    return {
        "title": title,
        "type": angle.type_hint,
        "entities": [],
        "angle": angle.id,
        "body_blocks": body,
        "facts": facts,
        "hashtags": tags,
        "cta": None,
        "source": source_dict,
        "editorial_note": note,
    }


def _build_post(pid: str, draft: dict[str, Any], angle: Angle, language: str, now: datetime) -> Post:
    post = Post(
        id=pid,
        language=language,
        type=draft["type"],
        angle=angle.id,
        entities=list(draft.get("entities") or []),
        title=draft["title"],
        body_blocks=list(draft.get("body_blocks") or []),
        facts=list(draft.get("facts") or []),
        hashtags=list(draft.get("hashtags") or []),
        cta=None,
        source=dict(draft.get("source") or {}),
        sources=[dict(draft["source"])] if draft.get("source") else [],
        origin="pipeline",
        editorial_note=str(draft.get("editorial_note") or ""),
        created_at=to_iso(now),
        updated_at=to_iso(now),
    )
    return post


# ---------------------------------------------------------------------------
# Source selection and daily budget
# ---------------------------------------------------------------------------
def choose_source_item(
    items: list[SourceItem],
    angle: Angle,
    language: str,
    *,
    consumed: set[str] | None = None,
) -> SourceItem | None:
    consumed = consumed or set()
    candidates = [item for item in items if item.id not in consumed and item.url]
    if not candidates:
        return None
    angle_tokens = {token for token in re.findall(r"[\w\u0600-\u06FF]+", (angle.label + " " + angle.text).lower()) if len(token) > 2}
    def score(item: SourceItem) -> tuple[float, str]:
        item_tokens = set(re.findall(r"[\w\u0600-\u06FF]+", (item.title + " " + item.summary).lower()))
        overlap = len(angle_tokens & item_tokens)
        language_bonus = 1.5 if item.language == language else 0.0
        published = parse_iso(item.published_at)
        recency = (published.timestamp() / 1e10) if published else 0.0
        return (overlap * 1.0 + language_bonus + float(item.weight) * 0.5 + recency, item.id)
    candidates.sort(key=score, reverse=True)
    return candidates[0]


def posts_count_today(cfg: Config, queue: QueueStore, day: str) -> dict[str, int]:
    counts = {"fa": 0, "en": 0}
    for post in queue.posts:
        language = post.language if post.language in LANGUAGES else "fa"
        created_day = cfg.local_day(parse_iso(post.created_at) or utcnow())
        scheduled_today = any(
            variant.is_live and variant.scheduled_at and cfg.local_day(parse_iso(variant.scheduled_at)) == day
            for variant in post.variants.values()
        )
        if created_day == day or scheduled_today:
            counts[language] = counts.get(language, 0) + 1
    return counts


def _language_sequence(remaining: dict[str, int], order: list[str], limit: int) -> list[str]:
    queue: list[str] = [lang for lang in order if remaining.get(lang, 0) > 0]
    sequence: list[str] = []
    left = dict(remaining)
    while len(sequence) < limit and any(left.get(lang, 0) > 0 for lang in order):
        for lang in order:
            if len(sequence) >= limit:
                break
            if left.get(lang, 0) > 0:
                sequence.append(lang)
                left[lang] -= 1
    return sequence


# ---------------------------------------------------------------------------
# Optional LLM editorial review (offline fallback)
# ---------------------------------------------------------------------------
def offline_editorial_review(post: Post, report: dict[str, Any], cfg: Config) -> dict[str, Any]:
    """Deterministic fallback for the editorial pass (no LLM)."""
    score = round(float(report.get("score") or 0.0), 2)
    return {
        "enabled": True,
        "provider": "offline_fallback",
        "fallback": True,
        "fallback_reason": "",
        "score": score,
        "passed": bool(accept_report(report, cfg)),
        "issues": [],
    }


def build_editorial_prompt(post: Post, report: dict[str, Any], language: str) -> str:
    body = body_plain_text(post)
    return (
        "You are the senior editor of Lumina. Review the post below for naturalness, "
        "clarity, tone, and quality. Do NOT rewrite it; only grade it.\n"
        f"Language: {language}\n"
        "Return ONLY JSON: {\"score\": 0-10 number, \"passed\": boolean, \"issues\": [short strings]}.\n"
        f"Deterministic QC score: {report.get('score')}\n"
        f"Title: {post.title}\n"
        f"Type: {post.type}\n"
        f"Body:\n{body[:3500]}\n"
        "Penalize unnatural machine-like phrasing, awkward transitions, repetition, or factual overreach."
    )


def run_editorial_review(
    cfg: Config,
    post: Post,
    report: dict[str, Any],
    *,
    service: Any = None,
    system_prompt: str = "",
    day: str = "",
    language: str = "fa",
    angle_id: str = "",
    dry_run: bool = False,
    llm_service: Any = None,
) -> dict[str, Any]:
    """Run the optional editorial pass, falling back to deterministic review."""
    if not cfg.get_bool("content.editorial.enabled", False):
        return {"enabled": False, "passed": True, "score": None, "provider": "", "issues": []}
    min_score = max(0.0, min(10.0, cfg.get_float("content.editorial.min_score", 6.5)))

    def _fallback(reason: str) -> dict[str, Any]:
        review = offline_editorial_review(post, report, cfg)
        review["fallback_reason"] = truncate(reason, 220)
        return review

    if dry_run and llm_service is None:
        return _fallback("dry-run: no live LLM call")
    if service is None:
        return _fallback("LLM service unavailable")
    prompt = build_editorial_prompt(post, report, language)
    try:
        result = _safe_llm(
            service, system_prompt or build_system_prompt(cfg), prompt,
            f"{day}:{angle_id}:{language}:editorial:{post.id}",
        )
    except Exception as exc:  # noqa: BLE001 - editorial must never break the pipeline
        return _fallback(f"editorial LLM failed: {exc}")
    data = result.data if isinstance(getattr(result, "data", None), dict) else None
    if not isinstance(data, dict):
        return _fallback("editorial LLM returned malformed JSON")
    try:
        score = float(data.get("score"))
    except (TypeError, ValueError):
        return _fallback("editorial LLM returned no numeric score")
    score = round(max(0.0, min(10.0, score)), 2)
    raw_issues = data.get("issues") if isinstance(data.get("issues"), list) else []
    issues: list[str] = []
    for item in raw_issues[:6]:
        text = item.get("message") if isinstance(item, dict) else item
        cleaned = normalize_ws(str(text or ""))
        if cleaned:
            issues.append(truncate(cleaned, 200))
    raw_passed = data.get("passed")
    passed = bool(score >= min_score and (raw_passed is None or bool(raw_passed)))
    return {
        "enabled": True,
        "provider": getattr(result, "provider", "") or "llm",
        "cached": bool(getattr(result, "cached", False)),
        "fallback": False,
        "fallback_reason": "",
        "score": score,
        "passed": passed,
        "min_score": min_score,
        "issues": issues,
    }


# ---------------------------------------------------------------------------
# Proposed angles (from fresh source items / trends / coverage gaps)
# ---------------------------------------------------------------------------
def _looks_persian(text: str) -> bool:
    return bool(re.search(r"[\u0600-\u06FF]", str(text or "")))


def propose_angles(
    cfg: Config,
    state: StateStore,
    queue: QueueStore | None,
    *,
    source_items: Iterable[SourceItem] | None = None,
    trends: Iterable[dict[str, Any]] | None = None,
    now: datetime | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Deterministic angle proposals for the dashboard (no LLM, no network)."""
    now = ensure_aware(now or utcnow())
    limit = max(1, int(limit))
    existing_ids = {str(item.get("id") or "") for item in state.proposed_angles()}
    existing_ids.update(angle.id for angle in load_angles(cfg))
    proposals: list[dict[str, Any]] = []

    for item in list(source_items or [])[:limit]:
        if not item.url:
            continue
        lang = item.language if item.language in LANGUAGES else ("fa" if _looks_persian(item.title) else "en")
        title = normalize_ws(item.title or item.url)
        angle_id = "prop_" + short_hash("proposed-angle", item.url, title, length=10)
        if angle_id in existing_ids:
            continue
        published = parse_iso(item.published_at)
        fresh = bool(published and (now - ensure_aware(published)) <= timedelta(hours=48))
        summary = truncate(normalize_ws(item.summary or item.text or title), 260)
        label = truncate(("زاویهٔ منبع: " if lang == "fa" else "Source angle: ") + title, 110)
        body = (
            "بر اساس منبع تازه، یک نکتهٔ کاربردی و قابل استناد برای مخاطب بنویس: " + summary
            if lang == "fa" else
            "Turn this fresh source into one practical, source-grounded takeaway: " + summary
        )
        proposals.append({
            "id": angle_id,
            "label": label,
            "lang": lang,
            "language": lang,
            "type_hint": "news" if fresh else "short_tip",
            "text": truncate(body, 360),
            "tags": ["source", item.source],
            "needs_source": True,
            "media_hint": "quote_card",
            "origin": "source",
            "source_url": item.url,
            "source_title": title[:160],
            "source": item.source,
            "created_at": to_iso(now),
        })
        existing_ids.add(angle_id)
        if len(proposals) >= limit:
            break

    for trend in list(trends or []):
        if len(proposals) >= limit:
            break
        topic = normalize_ws(str(trend.get("topic") or ""))
        if not topic:
            continue
        lang = "fa" if _looks_persian(topic) else "en"
        angle_id = "trend_" + short_hash("trend-angle", topic.lower(), length=10)
        if angle_id in existing_ids:
            continue
        sources = [str(name) for name in (trend.get("sources") or [])][:4]
        samples = [truncate(str(title), 140) for title in (trend.get("sample_titles") or [])][:3]
        label = truncate(("موضوع داغ: " if lang == "fa" else "Trending topic: ") + topic, 110)
        text = (
            f"موضوع «{topic}» در {len(sources) or 1} منبع دیده شده است. یک جمع‌بندی کوتاه و مستند بنویس"
            + (("؛ نمونه‌ها: " + " | ".join(samples)) if samples else "")
        )
        proposals.append({
            "id": angle_id,
            "label": label,
            "lang": lang,
            "language": lang,
            "type_hint": "news",
            "text": truncate(text, 360),
            "tags": ["trend", "source"],
            "needs_source": True,
            "media_hint": "quote_card",
            "origin": "trend",
            "source_url": "",
            "source": "trend:" + ",".join(sources),
            "breaking": bool(trend.get("breaking")),
            "score": trend.get("score"),
            "created_at": to_iso(now),
        })
        existing_ids.add(angle_id)

    if len(proposals) < limit and queue is not None:
        recent = sorted(
            (post for post in queue.posts if post.type and post.language in LANGUAGES),
            key=lambda post: (post.created_at or "", post.id),
            reverse=True,
        )[:30]
        counts: dict[tuple[str, str], int] = {}
        for post in recent:
            counts[(post.language, post.type)] = counts.get((post.language, post.type), 0) + 1
        for lang in ("fa", "en"):
            for type_hint in ("tutorial", "tool_of_day", "short_tip", "explainer", "comparison", "challenge"):
                if counts.get((lang, type_hint), 0) > 0:
                    continue
                angle_id = f"gap_{lang}_{type_hint}"
                if angle_id in existing_ids:
                    continue
                label = (
                    f"شکاف محتوایی: {type_hint} ({lang})"
                    if lang == "fa" else f"Content gap: {type_hint} ({lang})"
                )
                text = (
                    f"در ۳۰ پست اخیر زبان {lang} هیچ پست {type_hint} نبوده؛ یک ایدهٔ تازه در این قالب پیشنهاد بده."
                    if lang == "fa" else
                    f"No {type_hint} post appeared in the last 30 {lang} posts; propose a fresh idea in this format."
                )
                proposals.append({
                    "id": angle_id,
                    "label": label,
                    "lang": lang,
                    "language": lang,
                    "type_hint": type_hint,
                    "text": text,
                    "tags": ["gap", type_hint],
                    "needs_source": False,
                    "media_hint": "quote_card",
                    "origin": "gap",
                    "source_url": "",
                    "created_at": to_iso(now),
                })
                existing_ids.add(angle_id)
                if len(proposals) >= limit:
                    break
            if len(proposals) >= limit:
                break
    return proposals[:limit]


# ---------------------------------------------------------------------------
# Owner input pipeline (/idea, /test; origin="owner", forced approval)
# ---------------------------------------------------------------------------
OWNER_COMMON_WORDS = {
    "the", "this", "that", "these", "those", "write", "make", "create", "please", "explain",
    "tell", "compare", "review", "share", "post", "today", "also", "and", "but", "for", "with",
    "about", "from", "into", "your", "our", "how", "what", "why", "when", "where", "which",
    "can", "could", "should", "would", "need", "want", "give", "use", "using", "add", "draft",
    "idea", "test", "note", "here", "there", "then", "than", "have", "has", "are", "was", "were",
    "will", "just", "like", "some", "more", "most", "very", "really", "good", "best", "new",
}


def detect_owner_language(text: str) -> str:
    return "fa" if _looks_persian(text) else "en"


def _owner_angle(kind: str, language: str, text: str) -> Angle:
    label = ("ایدهٔ مالک" if language == "fa" else "Owner idea")
    if kind == "test":
        label = ("آزمایش مالک" if language == "fa" else "Owner test")
    return Angle(
        id=f"owner_{kind}",
        label=label,
        lang=language,
        type_hint="short_tip",
        text=truncate(normalize_ws(text), 300),
        tags=["owner", kind],
        needs_source=False,
        media_hint="quote_card",
    )


def owner_offline_draft(text: str, language: str, kind: str = "idea") -> dict[str, Any]:
    """Deterministic owner-input draft that never needs an LLM."""
    clean = normalize_ws(text)
    first = re.split(r"(?<=[.!?؟])\s+|\n+", clean)[0].strip() if clean else ""
    first = first or clean
    if len(first) < 18:
        first = ("ایدهٔ مالک: " if language == "fa" else "Owner idea: ") + first
    title = truncate(first, 108)
    paragraphs = [normalize_ws(part) for part in re.split(r"\n+", clean) if normalize_ws(part)]
    if len(paragraphs) >= 2:
        blocks_text = paragraphs[:4]
    elif len(clean) > 280:
        sentences = [part.strip() for part in re.split(r"(?<=[.!?؟])\s+", clean) if part.strip()]
        if len(sentences) >= 2:
            mid = max(1, len(sentences) // 2)
            blocks_text = [" ".join(sentences[:mid]), " ".join(sentences[mid:])]
        else:
            words = clean.split()
            mid = max(1, len(words) // 2)
            blocks_text = [" ".join(words[:mid]), " ".join(words[mid:])]
    else:
        blocks_text = [clean]
    if len(blocks_text) < 2:
        blocks_text.append(
            "اگر این موضوع برایت کاربردی بود، همین امروز یک قدم کوچک برایش بردار."
            if language == "fa" else
            "If this idea is useful to you, take one small step on it today."
        )
    blocks = [{"kind": "paragraph", "text": truncate(part, 1200)} for part in blocks_text if part.strip()]
    return {
        "title": title,
        "type": "short_tip",
        "entities": [],
        "angle": f"owner_{kind}",
        "body_blocks": blocks,
        "facts": [],
        "hashtags": ["#هوش_مصنوعی"] if language == "fa" else ["#AI"],
        "cta": None,
        "source": {},
        "editorial_note": "",
    }


def owner_missing_facts(original: str, draft: dict[str, Any]) -> list[str]:
    """Return facts (links, numbers, names, quoted terms) dropped by polish."""
    blob = json.dumps(draft, ensure_ascii=False)
    blob_norm = normalize_fa(blob).lower()
    blob_numbers = set(re.findall(r"\d+(?:[.,]\d+)?", normalize_fa(blob)))
    missing: list[str] = []

    def _add(token: str) -> None:
        token = token.strip()
        if token and token not in missing:
            missing.append(token)

    for url in re.findall(r"https?://[^\s]+", original):
        cleaned = url.rstrip(".,;:،؛)»\"'")
        if cleaned and cleaned not in blob:
            _add(cleaned)
    for number in re.findall(r"\d+(?:[.,]\d+)?", normalize_fa(original)):
        if number not in blob_numbers:
            _add(number)
    for token in re.findall(r"\b[A-Z][A-Za-z0-9_.+-]{1,}\b", original):
        if token.lower() in OWNER_COMMON_WORDS:
            continue
        if token.lower() not in blob_norm:
            _add(token)
    for match in re.finditer(r"«([^»]{2,60})»|\"([^\"]{2,60})\"", original):
        quoted = next((group for group in match.groups() if group), "")
        if quoted and normalize_fa(quoted).lower() not in blob_norm:
            _add(quoted)
    return missing


def build_owner_system_prompt(cfg: Config) -> str:
    return (
        build_system_prompt(cfg).strip()
        + "\nOWNER INPUT RULES (highest priority):\n"
        "- The owner's message is the source of truth. Preserve EVERY number, date, link, and proper/product name exactly.\n"
        "- Do not invent facts, statistics, prices, access claims, links, or news not present in the owner's message.\n"
        "- Polish the idea into a clear, natural, practical Lumina post in the requested language.\n"
        "- facts must be an empty list; cta must be null; hashtags 0-3; title 12-115 characters; 2-5 body blocks.\n"
    )


def build_owner_user_prompt(cfg: Config, text: str, language: str, kind: str) -> str:
    return "\n".join([
        f"Turn this owner {kind} input into one polished social media post for Lumina.",
        f"Language: {language} ({'Persian' if language == 'fa' else 'English'}).",
        "Required JSON keys: title, type, entities, angle, body_blocks, facts, hashtags, cta, editorial_note.",
        "- type: short_tip | tutorial | explainer | guide | tool_of_day | comparison | challenge | news (choose what fits).",
        "- body_blocks: 2-5 blocks (paragraph | heading | list | quote | code | poll).",
        "- facts: [] (empty list).",
        "- hashtags: 0-3 tags starting with #.",
        "- cta: null.",
        "- editorial_note: short note for the admin or empty string.",
        f"angle: owner_{kind}",
        "",
        "OWNER MESSAGE (verbatim, preserve all facts/numbers/links/names):",
        text,
        "",
        "Return the JSON object now.",
    ])


def create_owner_post(
    cfg: Config,
    state: StateStore,
    queue: QueueStore,
    text: str,
    *,
    kind: str = "idea",
    by: str = "admin",
    now: datetime | None = None,
    dry_run: bool = False,
    llm_service: Any = None,
) -> dict[str, Any]:
    """Turn an owner message into a polished queued post awaiting approval."""
    now = ensure_aware(now or utcnow())
    clean = normalize_ws(str(text or ""))
    if not clean:
        return {"ok": False, "error": "متن ورودی خالی است."}
    max_chars = max(50, cfg.get_int("content.owner.max_chars", 4000))
    if len(clean) > max_chars:
        return {"ok": False, "error": f"متن ورودی بیش از حد طولانی است (حداکثر {max_chars} کاراکتر)."}
    language = detect_owner_language(clean)
    kind = "test" if str(kind).strip().lower() == "test" else "idea"
    angle = _owner_angle(kind, language, clean)
    warnings: list[str] = []
    provider = "offline"
    draft = owner_offline_draft(clean, language, kind)
    if cfg.get_bool("content.owner.polish", True) and not dry_run:
        service = llm_service if llm_service is not None else LLMService(cfg, state, now=now, dry_run=dry_run)
        try:
            result = _safe_llm(
                service,
                build_owner_system_prompt(cfg),
                build_owner_user_prompt(cfg, clean, language, kind),
                f"{cfg.local_day(now)}:owner:{kind}:{language}:{short_hash(clean, length=12)}",
            )
            polished = normalize_draft(result.data, cfg=cfg, angle=angle, language=language, source_item=None)
            missing = owner_missing_facts(clean, polished)
            if missing:
                warnings.append(
                    "بازنویسی هوش مصنوعی برخی جزئیات ورودی را حفظ نکرده بود؛ متن اصلی استفاده شد: "
                    + ", ".join(missing[:5])
                )
            else:
                polished["facts"] = []
                polished["cta"] = None
                if not polished.get("hashtags"):
                    polished["hashtags"] = draft.get("hashtags") or []
                draft = polished
                provider = str(getattr(result, "provider", "") or "llm")
        except Exception as exc:  # noqa: BLE001 - owner input must still work offline
            warnings.append(f"بازنویسی هوش مصنوعی در دسترس نبود؛ پیش‌نویس ساده ساخته شد: {truncate(str(exc), 160)}")
    draft["facts"] = []
    draft["cta"] = None
    marker = "ورودی مالک (/test - آزمایشی)" if (language == "fa" and kind == "test") else (
        "ورودی مالک (/idea)" if language == "fa" else (
            "Owner input (/test - test)" if kind == "test" else "Owner input (/idea)"
        )
    )
    note = normalize_ws(str(draft.get("editorial_note") or ""))
    draft["editorial_note"] = truncate((note + " | " if note else "") + marker, 500)

    seed = stable_hash("owner-post", to_iso(now), kind, language, clean)
    offset = int(seed[:6], 16) % 3600
    pid = new_post_id(now + timedelta(seconds=offset))
    while queue.find(pid):  # pragma: no cover - pathological collision
        offset += 1
        pid = new_post_id(now + timedelta(seconds=offset))
    post = _build_post(pid, draft, angle, language, now)
    post.origin = "owner"
    post.editorial_note = str(draft.get("editorial_note") or "")

    kb = ToolsKB.load(cfg.path("tools"))
    report = evaluate_post(post, cfg, state, queue=queue, kb=kb, now=now)
    apply_report(post, report, rewritten=0)
    if not accept_report(report, cfg):
        warnings.append("بررسی کیفیت (QC) نکاتی داشت؛ پست برای تأیید دستی نگه داشته شد.")

    targets = [
        name for name in cfg.enabled_platforms()
        if name in PUBLISHERS and platform_accepts_language(cfg, name, language)
    ]
    if not targets:
        return {"ok": False, "error": "هیچ پلتفرم فعالی زبان این ورودی را نمی‌پذیرد؛ تنظیمات پلتفرم‌ها را بررسی کن."}
    slots = plan_slots(cfg, post, queue, now=now, platforms=targets)

    media_result: dict[str, Any] = {"ok": False, "skipped": True, "dry_run": dry_run, "template": "", "files": [], "media": [], "warnings": [], "error": ""}
    if cfg.get_bool("media.enabled", True):
        try:
            media_result = render_post_media(
                cfg, post, media_hint="quote_card", kb=kb, dry_run=dry_run, now=now,
            )
        except Exception as exc:  # noqa: BLE001 - media failure must not lose owner input
            media_result = {"ok": False, "skipped": False, "dry_run": dry_run, "template": "", "files": [], "media": [], "warnings": [], "error": f"media crashed: {truncate(str(exc), 200)}"}
        warnings.extend(media_result.get("warnings") or [])
        if media_result.get("ok"):
            post.media = list(media_result.get("media") or [])
        elif media_result.get("error"):
            warnings.append(f"رسانه ساخته نشد: {truncate(str(media_result.get('error')), 160)}")
    post.quality["media"] = {
        "ok": bool(media_result.get("ok")),
        "skipped": bool(media_result.get("skipped")),
        "dry_run": bool(media_result.get("dry_run")),
        "template": media_result.get("template") or "",
        "files": list(media_result.get("files") or []),
        "error": str(media_result.get("error") or ""),
    }
    for platform in targets:
        post.variants[platform] = Variant(
            platform=platform,
            status=STATUS_AWAITING_APPROVAL,
            scheduled_at=slots.get(platform),
        )

    if not dry_run:
        try:
            queue.add(post)
        except ValueError:
            return {"ok": False, "error": "پستی با همین شناسه در صف وجود دارد؛ دوباره تلاش کن."}
        day = cfg.local_day(now)
        record_plan(
            state, day, post_id=post.id, language=language, angle=angle.id,
            title=post.title, slots=slots, score=report.get("score"), now=now,
        )
        for platform in targets:
            state.bump_daily(platform, "planned", day)
        state.bump("generated")
        state.record_owner_input(
            text=clean, kind=kind, post_id=post.id, language=language,
            status=STATUS_AWAITING_APPROVAL, now=now,
        )
        try:
            state.record_editor_log(day, {
                "at": to_iso(now),
                "generated": [{
                    "post_id": post.id,
                    "language": language,
                    "angle": angle.id,
                    "score": report.get("score"),
                    "platforms": slots,
                    "needs_verification": bool(report.get("needs_verification")),
                    "origin": "owner",
                    "kind": kind,
                }],
                "rejected": [],
                "errors": [],
                "sources": {},
            })
        except Exception as exc:  # noqa: BLE001 - logging must not lose the queued post
            warnings.append(f"ثبت گزارش ویرایشی ناموفق بود: {truncate(str(exc), 120)}")
        log.info("[owner] /%s from %s -> %s (%s)", kind, by, post.id, language)

    return {
        "ok": True,
        "post": post,
        "post_id": post.id,
        "kind": kind,
        "language": language,
        "provider": provider,
        "warnings": warnings,
        "report": report,
        "slots": slots,
        "targets": targets,
        "dry_run": bool(dry_run),
        "media": media_result,
    }


# ---------------------------------------------------------------------------
# Summary + orchestration
# ---------------------------------------------------------------------------
@dataclass
class ContentSummary:
    started_at: str
    day: str
    dry_run: bool = False
    collection: dict[str, Any] = field(default_factory=dict)
    generated: list[dict[str, Any]] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    proposed_angles: list[dict[str, Any]] = field(default_factory=list)
    skipped_reason: str = ""

    def counts(self) -> dict[str, int]:
        return {
            "generated": len(self.generated),
            "rejected": len(self.rejected),
            "errors": len(self.errors),
            "warnings": len(self.warnings),
            "proposed_angles": len(self.proposed_angles),
        }

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def lines(self) -> list[str]:
        rows: list[str] = []
        for item in self.generated:
            slots = ", ".join(f"{platform}={to_iso_text}" for platform, to_iso_text in (item.get("platforms") or {}).items())
            rows.append(
                f"[generated] {item.get('post_id')} ({item.get('language')}) score={item.get('score')} "
                f"angle={item.get('angle')} {slots} media={len(item.get('media') or [])}"
            )
            for warning in item.get("warnings") or []:
                rows.append(f"  ⚠ {warning}")
        for item in self.rejected:
            rows.append(
                f"[rejected] ({item.get('language')}) angle={item.get('angle')} score={item.get('score')} "
                f"reason={item.get('reason')} issues={item.get('issue_codes')}"
            )
        if self.proposed_angles:
            rows.append(f"[proposed] {len(self.proposed_angles)} new angle suggestion(s)")
        for error in self.errors:
            rows.append(f"[error] {error}")
        for warning in self.warnings:
            rows.append(f"[warning] {warning}")
        return rows


def _safe_llm(service: Any, system: str, user: str, salt: str) -> LLMResult:
    result = service.generate_json(system, user, cache_salt=salt)
    if isinstance(result, LLMResult):
        return result
    if isinstance(result, dict) and isinstance(result.get("data"), dict):
        return LLMResult(data=result["data"], provider=str(result.get("provider") or "fake"), model=str(result.get("model") or ""), cached=bool(result.get("cached", False)))
    if isinstance(result, dict):
        return LLMResult(data=result, provider="fake", model="fake")
    raise LLMError("LLM service returned an unusable result")


def run_collect(
    cfg: Config,
    *,
    now: datetime | None = None,
    session: Any = None,
    dry_run: bool = False,
    feed_names: Iterable[str] | None = None,
    limit: int | None = None,
) -> CollectionSummary:
    now = ensure_aware(now or utcnow())
    state = StateStore.load(cfg.path("state"))
    summary = collect_sources(cfg, state, now=now, session=session, feed_names=feed_names, limit=limit, dry_run=dry_run, mark_health=True)
    if not dry_run and summary.results:
        state.prune(now)
        state.save()
    return summary


def run_content_pipeline(
    cfg: Config,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    languages: Iterable[str] | None = None,
    limit: int | None = None,
    no_media: bool = False,
    session: Any = None,
    llm_service: Any = None,
    renderer: Any = None,
) -> ContentSummary:
    """Run one content cycle. Safe to re-run; saves state/queue unless dry-run."""
    now = ensure_aware(now or utcnow())
    day = cfg.local_day(now)
    dry_run = bool(dry_run)
    summary = ContentSummary(started_at=to_iso(now), day=day, dry_run=dry_run)

    state = StateStore.load(cfg.path("state"))
    queue = QueueStore.load(cfg.path("queue"))
    kb = ToolsKB.load(cfg.path("tools"))
    angles = load_angles(cfg)
    banned_rules = load_banned_rules(cfg)
    state.ensure_first_run(now)

    active_targets = [name for name in cfg.enabled_platforms() if name in PUBLISHERS]
    if not active_targets:
        summary.errors.append("no enabled platform with an available adapter")
        summary.skipped_reason = "no_targets"
        return summary

    if not cfg.get_bool("sources.enabled", False) and dry_run:
        pass
    collection: CollectionSummary | None = None
    should_collect = cfg.get_bool("sources.enabled", False) and ((not dry_run) or session is not None)
    if should_collect:
        collection = collect_sources(cfg, state, now=now, session=session, dry_run=dry_run, mark_health=not dry_run)
        summary.collection = {**collection.counts(), "results": collection.results}
        for error in collection.errors:
            summary.warnings.append(f"source: {error}")
        if collection.skipped and collection.errors:
            summary.warnings.extend(collection.errors)
    else:
        summary.collection = {"feeds": 0, "ok": 0, "failed": 0, "blocked": 0, "items": 0, "new_items": 0, "results": [], "skipped": True}

    source_items = list(collection.new_items) if collection is not None else []
    consumed_sources: set[str] = set()
    source_available = any(item.url for item in source_items)

    targets_cfg = cfg.get_dict("content.posts_per_day", {"fa": 5, "en": 2})
    configured_languages = [str(lang).strip().lower() for lang in cfg.get_list("project.languages", ["fa", "en"]) if str(lang).strip().lower() in LANGUAGES]
    order = [lang for lang in configured_languages if lang in targets_cfg] or ["fa", "en"]
    requested = [str(lang).strip().lower() for lang in (languages or []) if str(lang).strip().lower() in LANGUAGES]
    if requested:
        order = [lang for lang in order if lang in requested] + [lang for lang in requested if lang not in order]
    existing = posts_count_today(cfg, queue, day)
    remaining: dict[str, int] = {}
    for lang in order:
        try:
            target = max(0, int(targets_cfg.get(lang, 0)))
        except (TypeError, ValueError):
            target = 0
        remaining[lang] = max(0, target - existing.get(lang, 0))
    max_per_run = max(0, cfg.get_int("writer.max_posts_per_run", 3))
    effective_limit = max_per_run if limit is None else max(0, min(int(limit), max_per_run))
    sequence = _language_sequence(remaining, order, min(effective_limit, sum(remaining.values())))
    if not sequence:
        summary.skipped_reason = "daily target already reached" if sum(remaining.values()) == 0 else "limit is zero"
        return summary

    service = llm_service if llm_service is not None else LLMService(cfg, state, now=now, dry_run=dry_run)
    system_prompt = build_system_prompt(cfg)
    reserved_angles: set[str] = set()
    extra_texts: list[str] = []
    max_rewrites = max(0, cfg.get_int("content.qc.max_rewrites", 1))
    recent_notes: list[str] = []
    generated_ids: set[str] = set()

    for slot_index, language in enumerate(sequence):
        # Dedicated platform rule: focus_language (e.g. X=en) limits which
        # platforms get a variant for this post's language.
        slot_targets = [name for name in active_targets if platform_accepts_language(cfg, name, language)]
        if not slot_targets:
            summary.warnings.append(f"no enabled platform accepts language={language}; skipping slot")
            continue
        # Try up to two angles per slot when the first one cannot produce an acceptable draft.
        attempts_for_slot = 2
        accepted = False
        for attempt_index in range(attempts_for_slot):
            try:
                angle, angle_warnings = select_angle(
                    cfg, state, angles, language, queue=queue, today=date.fromisoformat(day),
                    reserved=reserved_angles, source_available=source_available,
                    day=day,
                )
            except Exception as exc:  # noqa: BLE001 - never let angle pick crash the run
                summary.errors.append(f"angle selection failed: {exc}")
                break
            if angle is None:
                summary.warnings.append(f"no available angle for language={language}; skipping slot")
                break
            reserved_angles.add(angle.id)
            source_item: SourceItem | None = None
            if angle.needs_source:
                source_item = choose_source_item(source_items, angle, language, consumed=consumed_sources)
                if source_item is None:
                    summary.warnings.append(f"angle {angle.id} needs a source but none is available; trying another angle")
                    continue
                consumed_sources.add(source_item.id)
                if not dry_run:
                    state.mark_seen(source_item.source, source_item.id.split(":", 1)[-1], source_item.url, now)

            # --- generate draft --------------------------------------------
            provider_name = "offline"
            cached = False
            draft_dict: dict[str, Any] | None = None
            if dry_run and llm_service is None:
                draft_dict = offline_draft(angle, language, source_item)
                provider_name = "offline"
            else:
                user_prompt = build_user_prompt(
                    cfg, angle, language, source_item=source_item, kb=kb, state=state, queue=queue,
                    now=now, angle_warnings=angle_warnings,
                )
                try:
                    result = _safe_llm(service, system_prompt, user_prompt, f"{day}:{angle.id}:{language}")
                    draft_dict = normalize_draft(result.data, cfg=cfg, angle=angle, language=language, source_item=source_item)
                    provider_name = result.provider
                    cached = result.cached
                except LLMError as exc:
                    summary.errors.append(f"generation failed ({language}/{angle.id}): {truncate(str(exc), 220)}")
                    extra_texts.append(angle.label)
                    continue
                except Exception as exc:  # noqa: BLE001 - fake/custom service failure
                    summary.errors.append(f"generation crashed ({language}/{angle.id}): {truncate(str(exc), 200)}")
                    continue

            pid = new_post_id(now + timedelta(seconds=slot_index * 2 + attempt_index))
            post = _build_post(pid, draft_dict, angle, language, now)
            report = evaluate_post(
                post, cfg, state, queue=queue, kb=kb, banned_rules=banned_rules,
                extra_texts=extra_texts + recent_notes, now=now,
            )
            rewrite_count = 0
            final_draft = draft_dict
            while needs_rewrite(report, cfg) and rewrite_count < max_rewrites:
                if dry_run and llm_service is None:
                    break  # offline drafts are not rewritten with a network call
                rewrite_count += 1
                rewrite_prompt = build_rewrite_prompt(cfg, user_prompt, final_draft, report, angle, language, rewrite_count)
                try:
                    rewrite_result = _safe_llm(service, system_prompt, rewrite_prompt, f"{day}:{angle.id}:{language}:rewrite:{rewrite_count}")
                    rewritten_draft = normalize_draft(rewrite_result.data, cfg=cfg, angle=angle, language=language, source_item=source_item)
                except Exception as exc:  # noqa: BLE001
                    summary.errors.append(f"rewrite failed ({language}/{angle.id}): {truncate(str(exc), 200)}")
                    break
                final_draft = rewritten_draft
                post = _build_post(pid, final_draft, angle, language, now)
                report = evaluate_post(
                    post, cfg, state, queue=queue, kb=kb, banned_rules=banned_rules,
                    extra_texts=extra_texts + recent_notes, now=now,
                )
                provider_name = getattr(rewrite_result, "provider", provider_name)

            extra_texts.append(full_text_for_similarity(post))
            editorial: dict[str, Any] = {"enabled": False, "passed": True, "score": None, "provider": "", "issues": []}
            deterministic_ok = accept_report(report, cfg)
            if deterministic_ok:
                try:
                    editorial = run_editorial_review(
                        cfg, post, report,
                        service=service, system_prompt=system_prompt,
                        day=day, language=language, angle_id=angle.id,
                        dry_run=dry_run, llm_service=llm_service,
                    )
                except Exception as exc:  # noqa: BLE001 - editorial pass must never break the run
                    editorial = offline_editorial_review(post, report, cfg)
                    editorial["fallback_reason"] = truncate(str(exc), 200)
                if editorial.get("enabled"):
                    if editorial.get("fallback"):
                        summary.warnings.append(
                            f"editorial fallback ({post.id}): {editorial.get('fallback_reason') or 'offline'}"
                        )
                    post.quality["editorial"] = dict(editorial)
            editorial_failed = bool(editorial.get("enabled") and not editorial.get("passed", True))
            if not deterministic_ok or editorial_failed:
                issue_codes = sorted({str(issue.get("code")) for issue in report.get("issues") or []})
                if editorial_failed:
                    issue_codes = sorted(set(issue_codes) | {"editorial_low_score"})
                    reason = "editorial_low_score"
                else:
                    reason = "below_min_score" if not report.get("hard_fail") else "hard_fail"
                issues_list = list((report.get("issues") or [])[:8])
                if editorial_failed:
                    issues_list.append({
                        "code": "editorial_low_score", "severity": "medium",
                        "message": f"editorial score {editorial.get('score')} < {cfg.get_float('content.editorial.min_score', 6.5)}",
                    })
                    for note in (editorial.get("issues") or [])[:3]:
                        issues_list.append({"code": "editorial_issue", "severity": "low", "message": truncate(str(note), 160)})
                summary.rejected.append({
                    "post_id": pid,
                    "language": language,
                    "angle": angle.id,
                    "title": truncate(post.title, 120),
                    "score": report.get("score"),
                    "hard_fail": bool(report.get("hard_fail")),
                    "reason": reason,
                    "issue_codes": issue_codes,
                    "issues": issues_list[:10],
                    "rewrites": rewrite_count,
                    "provider": provider_name,
                    "editorial": editorial if editorial.get("enabled") else None,
                })
                recent_notes.append(truncate(post.title, 100))
                continue

            # --- accept: CTA, media, slots, variants ------------------------
            apply_report(post, report, rewritten=rewrite_count)
            if post.cta is None:
                try:
                    post.cta = select_cta(cfg, state, queue, language)
                except Exception as exc:  # noqa: BLE001 - CTA problems must never block a post
                    summary.warnings.append(f"CTA selection failed: {exc}")
                    post.cta = None
            warnings: list[str] = list(angle_warnings)
            media_result: dict[str, Any] = {"ok": False, "skipped": True, "dry_run": dry_run, "template": "", "files": [], "media": [], "warnings": [], "error": ""}
            if not no_media and cfg.get_bool("media.enabled", True):
                try:
                    media_result = render_post_media(
                        cfg, post, media_hint=angle.media_hint, kb=kb, renderer=renderer,
                        dry_run=dry_run, now=now,
                    )
                except Exception as exc:  # noqa: BLE001
                    media_result = {"ok": False, "skipped": False, "dry_run": dry_run, "template": "", "files": [], "media": [], "warnings": [], "error": f"media crashed: {truncate(str(exc), 200)}"}
            warnings.extend(media_result.get("warnings") or [])
            if media_result.get("ok"):
                post.media = list(media_result.get("media") or [])
            post.quality["media"] = {
                "ok": bool(media_result.get("ok")),
                "skipped": bool(media_result.get("skipped")),
                "dry_run": bool(media_result.get("dry_run")),
                "template": media_result.get("template") or "",
                "files": list(media_result.get("files") or []),
                "error": str(media_result.get("error") or ""),
            }
            if media_result.get("error"):
                summary.warnings.append(f"media ({post.id}): {media_result['error']}")
            media_required_missing = (
                cfg.get_bool("media.required", False)
                and not no_media
                and cfg.get_bool("media.enabled", True)
                and not media_result.get("ok")
            )
            if media_required_missing:
                warnings.append("media.required=true but rendering failed; variants need an image before publishing")
                post.editorial_note = (post.editorial_note + " | " if post.editorial_note else "") + "نیاز به تصویر (media rendering failed)"

            try:
                slots = plan_slots(cfg, post, queue, now=now, platforms=slot_targets)
            except Exception as exc:  # noqa: BLE001 - slot failure should not lose a good draft? reject with error
                summary.errors.append(f"slot planning failed ({post.id}): {exc}")
                summary.rejected.append({
                    "post_id": post.id, "language": language, "angle": angle.id, "title": truncate(post.title, 120),
                    "score": report.get("score"), "hard_fail": False, "reason": "slot_error",
                    "issue_codes": ["slot_error"], "issues": [], "rewrites": rewrite_count, "provider": provider_name,
                })
                continue

            base_status = initial_variant_status(cfg, state, post, now)
            variant_status = STATUS_NEEDS_IMAGE if (media_required_missing and not dry_run) else base_status
            for platform in slot_targets:
                post.variants[platform] = Variant(
                    platform=platform,
                    status=variant_status,
                    scheduled_at=slots.get(platform),
                )

            # In dry-run queue is mutated only in memory so previews/QC spacing look real.
            try:
                queue.add(post)
            except ValueError:
                summary.errors.append(f"duplicate post id {post.id}; skipped")
                continue
            generated_ids.add(post.id)
            accepted = True

            entry = {
                "post_id": post.id,
                "title": post.title,
                "language": language,
                "angle": angle.id,
                "type": post.type,
                "entities": list(post.entities),
                "score": report.get("score"),
                "subscores": report.get("subscores", {}),
                "needs_verification": bool(report.get("needs_verification")),
                "rewrites": rewrite_count,
                "provider": provider_name,
                "cached": cached,
                "source": dict(post.source or {}),
                "platforms": slots,
                "cta": (post.cta or {}).get("id") if isinstance(post.cta, dict) else None,
                "media": [item.get("path") for item in post.media],
                "editorial": editorial if editorial.get("enabled") else None,
                "warnings": warnings,
            }
            summary.generated.append(entry)
            if not dry_run:
                record_plan(state, day, post_id=post.id, language=language, angle=angle.id, title=post.title, slots=slots, score=report.get("score"), now=now)
                for platform in slot_targets:
                    state.bump_daily(platform, "planned", day)
                state.bump("generated")
                recent_notes.append(post.title)
            break  # next language slot

        if not accepted:
            continue

    # --- persist / logs -----------------------------------------------------
    if not dry_run:
        state.record_editor_log(day, {
            "at": to_iso(now),
            "generated": [
                {
                    "post_id": item["post_id"],
                    "language": item["language"],
                    "angle": item["angle"],
                    "score": item["score"],
                    "platforms": item["platforms"],
                    "needs_verification": bool(item.get("needs_verification")),
                }
                for item in summary.generated
            ],
            "rejected": [
                {"language": item["language"], "angle": item["angle"], "score": item["score"], "issue_codes": item["issue_codes"]}
                for item in summary.rejected
            ],
            "errors": summary.errors[-10:],
            "sources": summary.collection,
        })
        try:
            proposals = propose_angles(
                cfg, state, queue,
                source_items=source_items,
                trends=list(getattr(collection, "trends", []) or []) if collection is not None else [],
                now=now,
            )
            added = state.add_proposed_angles(proposals, limit=30)
            summary.proposed_angles = list(added)
        except Exception as exc:  # noqa: BLE001 - proposals are advisory
            summary.warnings.append(f"angle proposals failed: {exc}")
        try:
            prune_generated_media(cfg, queue, now=now)
        except Exception as exc:  # noqa: BLE001 - cleanup is best-effort
            summary.warnings.append(f"media cleanup failed: {exc}")
        state.prune(now)
        state.save()
        queue.save()
    return summary
