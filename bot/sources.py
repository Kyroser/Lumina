"""Source collection: RSS/Atom feeds with an offline-friendly parser.

feedparser is used when installed (requirements-content.txt), but a small
stdlib ElementTree parser covers RSS 2.0 and Atom so tests and local dry-runs
work without extra packages. trafilatura is optional and only used when
``sources.extract_full_text: true``.

Network failures never raise out of ``collect_sources``: each feed gets a
status (ok | failed | blocked) recorded in state's sources_health/sources_daily.
"""

from __future__ import annotations

import html
import logging
import re
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable
from urllib.parse import urlsplit

import requests

from bot.config import Config
from bot.state import StateStore
from bot.utils import (
    canonical_url,
    ensure_aware,
    is_http_url,
    normalize_ws,
    parse_iso,
    short_hash,
    stable_hash,
    strip_html,
    to_iso,
    truncate,
    utcnow,
)

log = logging.getLogger(__name__)

BLOCK_KEYWORDS = ("cloudflare", "captcha", "access denied", "blocked", "geo", "region", "forbidden", "sanction")


@dataclass
class SourceItem:
    id: str
    source: str
    title: str
    url: str
    summary: str = ""
    content: str = ""
    published_at: str = ""
    language: str = "en"
    weight: float = 1.0
    publisher: str = ""

    @property
    def text(self) -> str:
        return self.content.strip() or self.summary.strip()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "title": self.title,
            "url": self.url,
            "summary": self.summary,
            "content": self.content,
            "published_at": self.published_at,
            "language": self.language,
            "weight": self.weight,
            "publisher": self.publisher,
        }


@dataclass
class CollectionSummary:
    started_at: str
    day: str
    items: list[SourceItem] = field(default_factory=list)
    new_items: list[SourceItem] = field(default_factory=list)
    results: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    trends: list[dict[str, Any]] = field(default_factory=list)
    skipped: bool = False

    @property
    def ok_count(self) -> int:
        return sum(1 for item in self.results if item.get("status") == "ok")

    def counts(self) -> dict[str, int]:
        return {
            "feeds": len(self.results),
            "ok": self.ok_count,
            "failed": sum(1 for item in self.results if item.get("status") == "failed"),
            "blocked": sum(1 for item in self.results if item.get("status") == "blocked"),
            "items": len(self.items),
            "new_items": len(self.new_items),
        }

    def lines(self) -> list[str]:
        rows: list[str] = []
        for item in self.results:
            mark = {"ok": "ok", "failed": "FAILED", "blocked": "BLOCKED"}.get(str(item.get("status")), str(item.get("status")))
            line = f"[{mark}] {item.get('source')}: items={item.get('items', 0)}"
            if item.get("error"):
                line += f" error={truncate(item.get('error'), 120)}"
            rows.append(line)
        for trend in self.trends[:5]:
            rows.append(f"[trend] {trend.get('topic')}: score={trend.get('score')} sources={len(trend.get('sources') or [])}")
        return rows


def _feed_settings(raw: dict[str, Any]) -> dict[str, Any]:
    name = str(raw.get("name") or "").strip().lower()
    return {
        "name": name,
        "url": str(raw.get("url") or "").strip(),
        "language": "fa" if str(raw.get("language") or "en").strip().lower() == "fa" else "en",
        "weight": float(raw.get("weight", 1.0) or 1.0),
        "enabled": bool(raw.get("enabled", True)),
    }


def parse_published(value: Any) -> str:
    stamp = parse_iso(value)
    return to_iso(stamp) if stamp else ""


def _clean_text(value: Any, limit: int = 6000) -> str:
    text = html.unescape(strip_html(str(value or "")))
    text = normalize_ws(text)
    return truncate(text, limit, "…")


# ---------------------------------------------------------------------------
# Feed parsers
# ---------------------------------------------------------------------------
def _local(tag: str) -> str:
    return str(tag or "").rsplit("}", 1)[-1].lower()


def _child_text(node: ET.Element, *names: str) -> str:
    wanted = {name.lower() for name in names}
    for child in list(node):
        if _local(child.tag) in wanted:
            if _local(child.tag) == "link" and child.attrib.get("href"):
                rel = str(child.attrib.get("rel") or "alternate").lower()
                if rel == "alternate":
                    return str(child.attrib.get("href") or "").strip()
                continue
            text = "".join(child.itertext()).strip()
            if _local(child.tag) == "link" and text:
                return text
            if text:
                return text
    return ""


def _parse_stdlib(data: bytes, feed: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError(f"invalid XML: {exc}") from exc
    root_name = _local(root.tag)
    raw_items: list[ET.Element] = []
    if root_name == "rss":
        channel = next((child for child in list(root) if _local(child.tag) == "channel"), root)
        raw_items = [child for child in list(channel) if _local(child.tag) == "item"]
    elif root_name == "feed":
        raw_items = [child for child in list(root) if _local(child.tag) == "entry"]
    elif root_name == "rdf":
        raw_items = [child for child in list(root) if _local(child.tag) == "item"]

    parsed: list[dict[str, Any]] = []
    for node in raw_items:
        link = _child_text(node, "link")
        if not link:
            for child in list(node):
                if _local(child.tag) == "link" and child.attrib.get("href"):
                    link = str(child.attrib["href"]).strip()
                    break
        guid = _child_text(node, "guid", "id")
        title = _child_text(node, "title")
        description = _child_text(node, "description", "summary")
        content = _child_text(node, "encoded", "content")
        published = _child_text(node, "pubdate", "published", "updated", "date")
        parsed.append({
            "guid": guid,
            "title": title,
            "link": link,
            "summary": description,
            "content": content,
            "published": published,
        })
    return parsed


def _parse_feedparser(data: bytes, feed: dict[str, Any]) -> list[dict[str, Any]]:
    import feedparser  # type: ignore

    parsed_feed = feedparser.parse(data)
    entries = list(getattr(parsed_feed, "entries", []) or [])
    if not entries and getattr(parsed_feed, "bozo", False):
        raise ValueError(f"feedparser could not parse feed: {getattr(parsed_feed, 'bozo_exception', '')}")
    parsed: list[dict[str, Any]] = []
    for entry in entries:
        content_value = ""
        contents = entry.get("content") if hasattr(entry, "get") else None
        if isinstance(contents, list) and contents:
            first = contents[0]
            if isinstance(first, dict):
                content_value = str(first.get("value") or "")
        parsed.append({
            "guid": str(entry.get("id") or entry.get("guid") or ""),
            "title": str(entry.get("title") or ""),
            "link": str(entry.get("link") or ""),
            "summary": str(entry.get("summary") or ""),
            "content": content_value,
            "published": str(entry.get("published") or entry.get("updated") or ""),
        })
    return parsed


def parse_feed_bytes(data: bytes, feed: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse RSS/Atom bytes using feedparser if present, else stdlib XML."""
    try:
        import feedparser  # type: ignore  # noqa: F401
        use_feedparser = True
    except Exception:  # noqa: BLE001 - optional dependency
        use_feedparser = False
    if use_feedparser:
        try:
            return _parse_feedparser(data, feed)
        except Exception as exc:  # noqa: BLE001 - fall back to stdlib before giving up
            log.debug("feedparser failed for %s (%s); trying stdlib", feed.get("name"), exc)
    return _parse_stdlib(data, feed)


def _build_item(raw: dict[str, Any], feed: dict[str, Any], cfg: Config, now: datetime) -> SourceItem | None:
    url = str(raw.get("link") or "").strip()
    title = _clean_text(raw.get("title"), 300)
    if not title:
        return None
    published = parse_published(raw.get("published"))
    if published:
        stamp = parse_iso(published)
        max_age = cfg.get_float("sources.max_age_hours", 72)
        if stamp is not None and max_age > 0:
            age_hours = (now - stamp).total_seconds() / 3600.0
            if age_hours > max_age:
                return None
    summary = _clean_text(raw.get("summary"), 2000)
    content = _clean_text(raw.get("content"), 6000)
    guid = str(raw.get("guid") or "").strip()
    canonical = canonical_url(url) if url else ""
    identity = canonical or guid or title
    item_id = f"{feed['name']}:{short_hash(identity, length=10)}"
    publisher = str(feed["name"]).replace("-", " ").title()
    return SourceItem(
        id=item_id,
        source=feed["name"],
        title=title,
        url=url,
        summary=summary,
        content=content,
        published_at=published,
        language=feed["language"],
        weight=feed["weight"],
        publisher=publisher,
    )


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------
def _default_session(cfg: Config) -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": str(cfg.get("sources.user_agent") or "LuminaBot/2.0 (RSS reader)")})
    return session


def _response_blocked(response: Any) -> bool:
    status = int(getattr(response, "status_code", 0) or 0)
    if status in (403, 451):
        return True
    lowered = str(getattr(response, "text", "") or "")[:4000].lower()
    if status >= 400 and any(keyword in lowered for keyword in BLOCK_KEYWORDS):
        return True
    return status >= 400 and "<rss" not in lowered and "<feed" not in lowered and any(keyword in lowered for keyword in ("captcha", "cloudflare"))


def _maybe_extract_full_text(session: Any, item: SourceItem, cfg: Config) -> None:
    if not cfg.get_bool("sources.extract_full_text", False):
        return
    if len(item.text) >= 600 or not is_http_url(item.url):
        return
    try:
        import trafilatura  # type: ignore
    except Exception:  # noqa: BLE001 - optional dependency
        return
    try:
        response = session.get(item.url, timeout=max(1.0, cfg.get_float("sources.fetch_timeout_seconds", 15)))
        if int(getattr(response, "status_code", 0) or 0) >= 400:
            return
        extracted = trafilatura.extract(str(getattr(response, "text", "") or ""), include_comments=False, include_tables=False)
        if extracted and len(extracted.strip()) > len(item.text):
            item.content = truncate(normalize_ws(extracted), 6000, "…")
    except Exception as exc:  # noqa: BLE001 - extraction is best-effort
        log.debug("full-text extraction failed for %s: %s", item.url, exc)


def fetch_feed(
    feed: dict[str, Any],
    cfg: Config,
    *,
    session: Any,
    now: datetime,
) -> tuple[list[SourceItem], dict[str, Any]]:
    """Fetch + parse one feed. Never raises; result status is ok/failed/blocked."""
    result: dict[str, Any] = {"source": feed["name"], "status": "failed", "items": 0, "error": "", "url": feed["url"]}
    if not feed["name"] or not is_http_url(feed["url"]):
        result["error"] = "feed has no valid name/url"
        return [], result
    timeout = max(1.0, cfg.get_float("sources.fetch_timeout_seconds", 15))
    try:
        response = session.get(feed["url"], timeout=timeout)
    except requests.RequestException as exc:
        result["error"] = f"network error: {type(exc).__name__}: {truncate(str(exc), 140)}"
        return [], result
    except Exception as exc:  # noqa: BLE001 - injected clients / odd errors
        result["error"] = f"request failed: {type(exc).__name__}: {truncate(str(exc), 140)}"
        return [], result

    status_code = int(getattr(response, "status_code", 0) or 0)
    if status_code >= 400:
        result["status"] = "blocked" if _response_blocked(response) else "failed"
        result["error"] = f"HTTP {status_code}"
        return [], result
    content = getattr(response, "content", None)
    data = bytes(content) if content is not None else str(getattr(response, "text", "") or "").encode("utf-8", errors="replace")
    if not data.strip():
        result["error"] = "empty response body"
        return [], result
    try:
        raw_items = parse_feed_bytes(data, feed)
    except Exception as exc:  # noqa: BLE001 - malformed XML is a source failure
        lowered = data[:2000].decode("utf-8", errors="replace").lower()
        if any(keyword in lowered for keyword in BLOCK_KEYWORDS):
            result["status"] = "blocked"
        result["error"] = f"parse error: {exc}"
        return [], result

    max_items = max(1, cfg.get_int("sources.max_items_per_feed", 8))
    items: list[SourceItem] = []
    seen_local: set[str] = set()
    for raw in raw_items:
        item = _build_item(raw, feed, cfg, now)
        if item is None:
            continue
        key = canonical_url(item.url) if item.url else item.id
        if key in seen_local:
            continue
        seen_local.add(key)
        items.append(item)
    # Newest first when a date exists; preserve feed order otherwise.
    items.sort(key=lambda item: (parse_iso(item.published_at) is None, -(parse_iso(item.published_at) or now).timestamp(), item.weight), reverse=False)
    items = items[:max_items]
    extract_budget = max(0, cfg.get_int("sources.max_extract_per_feed", 2))
    if cfg.get_bool("sources.extract_full_text", False):
        for item in items[:extract_budget]:
            _maybe_extract_full_text(session, item, cfg)
    result["status"] = "ok"
    result["items"] = len(items)
    return items, result


TREND_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "your", "you", "are", "was",
    "were", "have", "has", "had", "not", "but", "how", "why", "what", "when", "who",
    "will", "can", "could", "should", "would", "about", "into", "over", "under", "after",
    "before", "more", "most", "new", "news", "today", "now", "its", "it's", "their",
    "they", "them", "use", "using", "used", "make", "makes", "made", "get", "gets",
    "best", "top", "guide", "review", "reviews", "show", "video", "podcast", "blog",
    "post", "article", "week", "year", "day", "first", "last", "next", "all", "one",
    "two", "via", "com", "www", "http", "https", "html", "ai", "artificial", "intelligence",
    "هوش", "مصنوعی", "برای", "از", "با", "این", "آن", "که", "را", "در", "به", "تا", "هم",
    "یک", "های", "ها", "است", "هست", "بود", "شد", "شود", "شده", "را", "بر", "اگر", "اما",
    "چه", "چون", "پس", "هر", "نه", "بله", "خود", "همه", "بدون", "طور", "مثل", "بین",
    "بیشتر", "جدید", "تازه", "امروز", "دیروز", "فردا", "هفته", "سال", "روز", "ماه", "خبر",
    "اخبار", "مقاله", "ویدیو", "بررسی", "آموزش", "راهنما", "بهترین", "چطور", "چگونه",
}


def _trend_tokens(text: str) -> list[str]:
    words = re.findall(r"[A-Za-z][A-Za-z0-9.+#\-]{2,}|[\u0600-\u06FF]{3,}", str(text or "").lower())
    tokens: list[str] = []
    for word in words:
        cleaned = word.strip(".-+#")
        if not cleaned or len(cleaned) < 3 or cleaned.isdigit():
            continue
        if cleaned in TREND_STOPWORDS or cleaned.isdigit():
            continue
        tokens.append(cleaned)
    return tokens


def detect_trends(items: Iterable[SourceItem], now: datetime | None = None, *, limit: int = 8) -> list[dict[str, Any]]:
    """Find topics that appear across multiple recent source items.

    Deterministic and network-free: tokens from titles/summaries that repeat
    across items (or, with a bonus, across distinct feeds) become trend topics.
    Recent items (last 12h) that are covered by 2+ feeds are marked ``breaking``.
    """
    now = ensure_aware(now or utcnow())
    rows = list(items or [])
    info: dict[str, dict[str, Any]] = {}
    for item in rows:
        unique_terms = set(_trend_tokens((item.title or "") + " " + (item.summary or "")))
        published = parse_iso(item.published_at)
        fresh = bool(published and (now - ensure_aware(published)) <= timedelta(hours=12))
        for term in unique_terms:
            bucket = info.setdefault(term, {"count": 0, "sources": set(), "titles": [], "fresh": False, "weight": 0.0})
            bucket["count"] += 1
            bucket["sources"].add(item.source)
            if len(bucket["titles"]) < 3 and item.title and item.title not in bucket["titles"]:
                bucket["titles"].append(item.title)
            bucket["fresh"] = bool(bucket["fresh"] or fresh)
            bucket["weight"] = max(float(bucket["weight"]), float(item.weight or 1.0))
    topics: list[dict[str, Any]] = []
    for term, bucket in info.items():
        sources = sorted(bucket["sources"])
        if bucket["count"] < 2 and len(sources) < 2:
            continue
        if len(term) < 3:
            continue
        score = round(bucket["count"] * 1.0 + len(sources) * 2.0 + float(bucket["weight"]) * 0.5 + (1.5 if bucket["fresh"] else 0.0), 2)
        topics.append({
            "topic": term,
            "count": bucket["count"],
            "sources": sources,
            "source_count": len(sources),
            "fresh": bool(bucket["fresh"]),
            "breaking": bool(bucket["fresh"] and len(sources) >= 2),
            "score": score,
            "sample_titles": bucket["titles"],
        })
    topics.sort(key=lambda row: (-row["score"], -row["count"], row["topic"]))
    return topics[: max(1, int(limit))]


def collect_sources(
    cfg: Config,
    state: StateStore,
    *,
    now: datetime | None = None,
    session: Any = None,
    feed_names: Iterable[str] | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    mark_health: bool = True,
) -> CollectionSummary:
    """Fetch enabled feeds, classify results and optionally record health."""
    now = ensure_aware(now or utcnow())
    summary = CollectionSummary(started_at=to_iso(now), day=cfg.local_day(now))
    if not cfg.get_bool("sources.enabled", False):
        summary.skipped = True
        return summary

    wanted = {str(name).strip().lower() for name in (feed_names or []) if str(name).strip()}
    feeds: list[dict[str, Any]] = []
    for raw in cfg.get_list("sources.feeds", []):
        if not isinstance(raw, dict):
            continue
        feed = _feed_settings(raw)
        if not feed["name"] or not feed["enabled"]:
            continue
        if wanted and feed["name"] not in wanted:
            continue
        feeds.append(feed)
    if not feeds:
        summary.skipped = True
        summary.errors.append("no enabled source feeds configured")
        return summary

    if dry_run and session is None:
        summary.skipped = True
        summary.errors.append("dry-run: feed fetching skipped (no network calls)")
        for feed in feeds:
            summary.results.append({"source": feed["name"], "status": "skipped", "items": 0, "error": "dry-run", "url": feed["url"]})
        return summary

    client = session if session is not None else _default_session(cfg)
    max_total = max(1, cfg.get_int("sources.max_items_per_run", 20))
    if limit is not None and int(limit) > 0:
        max_total = min(max_total, int(limit))

    for feed in feeds:
        items, result = fetch_feed(feed, cfg, session=client, now=now)
        summary.results.append(result)
        if result["status"] != "ok":
            summary.errors.append(f"{feed['name']}: {result['error']}")
            continue
        summary.items.extend(items)
        if len(summary.items) >= max_total:
            break
    summary.items = summary.items[:max_total]

    # De-duplicate by canonical URL across feeds, keeping higher-weight source first.
    deduped: list[SourceItem] = []
    seen_urls: set[str] = set()
    for item in sorted(summary.items, key=lambda entry: (-entry.weight, entry.source, entry.title)):
        key = canonical_url(item.url) if item.url else item.id
        if key in seen_urls:
            continue
        seen_urls.add(key)
        deduped.append(item)
    summary.items = deduped
    summary.new_items = [
        item for item in summary.items
        if not state.is_seen(item.source, item.id.split(":", 1)[-1], item.url)
    ]

    summary.trends = detect_trends(summary.items, now, limit=max(1, min(12, cfg.get_int("sources.trends_limit", 8))))
    if mark_health and not dry_run:
        state.record_sources_day(summary.day, summary.results)
        state.data["last_collect_at"] = to_iso(now)
        state.data["trending"] = {
            "day": summary.day,
            "updated_at": to_iso(now),
            "topics": summary.trends,
        }
        if summary.new_items:
            state.bump("collected", len(summary.new_items))
    return summary
