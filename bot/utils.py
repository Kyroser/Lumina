"""Shared helpers: time, HTML escaping, JSON files, retries, hashing.

Nothing Telegram / Bale / LLM specific lives here. Reused and adapted from the
author's previous project (telegram-lotm-bot). python-dateutil is NOT required:
stdlib ``datetime.fromisoformat`` + ``email.utils`` cover everything we need.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import random
import re
import tempfile
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

log = logging.getLogger(__name__)

UTC = timezone.utc
T = TypeVar("T")

TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "fbclid", "gclid", "dclid", "msclkid", "igshid", "mc_cid",
    "mc_eid", "ref", "ref_src", "ref_url", "source", "cmpid", "ocid",
    "yclid", "s_kwcid", "_hsenc", "_hsmi", "spm", "share_id",
}


# ---------------------------------------------------------------------------
# Time (all internal timestamps are aware UTC, serialized as ISO-8601)
# ---------------------------------------------------------------------------
def utcnow() -> datetime:
    return datetime.now(UTC)


def ensure_aware(dt: datetime) -> datetime:
    """Attach UTC to naive datetimes; convert aware ones to UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def parse_iso(value: Any) -> datetime | None:
    """Parse ISO-8601 (with Z or offset) or RFC-2822 strings into aware UTC."""
    if not value:
        return None
    if isinstance(value, datetime):
        return ensure_aware(value)
    text = str(value).strip()
    if not text:
        return None
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        return ensure_aware(datetime.fromisoformat(candidate))
    except ValueError:
        pass
    try:
        parsed = parsedate_to_datetime(text)
        if parsed is not None:
            return ensure_aware(parsed)
    except (TypeError, ValueError, IndexError):
        pass
    return None


def to_iso(dt: datetime) -> str:
    return ensure_aware(dt).isoformat(timespec="seconds")


def hours_since(then: datetime, now: datetime | None = None) -> float:
    now = now or utcnow()
    return max(0.0, (ensure_aware(now) - ensure_aware(then)).total_seconds() / 3600.0)


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


# ---------------------------------------------------------------------------
# URLs, hashing
# ---------------------------------------------------------------------------
def is_http_url(value: str | None) -> bool:
    if not value:
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def canonical_url(url: str | None) -> str:
    """Normalise a URL for dedupe: drop tracking params, fragments, trailing /."""
    if not is_http_url(url):
        return (url or "").strip()
    parts = urlsplit(str(url).strip())
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in TRACKING_PARAMS and not key.lower().startswith("utm_")
    ]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), host, path, urlencode(query), ""))


def stable_hash(*parts: Any) -> str:
    joined = "\x1f".join(str(part) for part in parts)
    return hashlib.sha1(joined.encode("utf-8")).hexdigest()


def short_hash(*parts: Any, length: int = 10) -> str:
    return stable_hash(*parts)[: max(4, int(length))]


# ---------------------------------------------------------------------------
# Text / HTML
# ---------------------------------------------------------------------------
class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def strip_html(text: str | None) -> str:
    """Return human-visible text of an HTML fragment (entities decoded)."""
    if not text:
        return ""
    parser = _TextExtractor()
    try:
        parser.feed(str(text))
        parser.close()
        return "".join(parser.parts)
    except Exception:  # pragma: no cover - extremely malformed markup
        return re.sub(r"<[^>]+>", "", str(text))


def visible_len(html_text: str | None) -> int:
    """Character count the way Telegram/Bale count a message (tags excluded)."""
    return len(strip_html(html_text))


def escape_html(text: Any) -> str:
    """Escape for Telegram-style HTML. Quotes are fine inside text nodes."""
    return html.escape(str(text if text is not None else ""), quote=False)


def escape_attr(text: Any) -> str:
    """Escape for an HTML attribute value (href=...)."""
    return html.escape(str(text if text is not None else ""), quote=True)


def normalize_ws(text: Any) -> str:
    return " ".join(str(text or "").split())


def truncate(text: Any, limit: int, suffix: str = "…") -> str:
    value = str(text if text is not None else "")
    limit = max(1, int(limit))
    if len(value) <= limit:
        return value
    if limit <= len(suffix):
        return value[:limit]
    return value[: limit - len(suffix)].rstrip() + suffix


def truncate_html_visible(html_text: str, limit: int) -> str:
    """Cut HTML so its VISIBLE text is <= limit, keeping tags balanced.

    Used for photo captions (Telegram hard limit: 1024 visible characters).
    This is a simple tag-stack walker; it never splits inside a tag because the
    input is our own generated markup.
    """
    html_text = html_text or ""
    if visible_len(html_text) <= limit:
        return html_text
    token_re = re.compile(r"(<[^>]*>)")
    out: list[str] = []
    stack: list[str] = []
    used = 0
    for token in token_re.split(html_text):
        if not token:
            continue
        if token.startswith("<") and token.endswith(">"):
            match = re.match(r"</?\s*([A-Za-z][A-Za-z0-9-]*)", token)
            if match:
                name = match.group(1).lower()
                if token.startswith("</"):
                    for index in range(len(stack) - 1, -1, -1):
                        if stack[index] == name:
                            stack.pop(index)
                            break
                elif not token.rstrip().endswith("/>"):
                    stack.append(name)
            out.append(token)
            continue
        remaining = limit - used
        if remaining <= 0:
            break
        piece = html.unescape(token) if "&" in token else token
        if len(piece) <= remaining:
            out.append(token)
            used += len(piece)
        else:
            out.append(escape_html(piece[: max(0, remaining - 1)].rstrip() + "…"))
            used = limit
            break
    out.extend(f"</{name}>" for name in reversed(stack))
    return "".join(out)


# ---------------------------------------------------------------------------
# JSON / files (atomic writes so a killed runner never corrupts state)
# ---------------------------------------------------------------------------
def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def atomic_write_text(path: Path, text: str) -> None:
    ensure_parent(path)
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=str(path.parent),
            prefix=path.name + ".", suffix=".tmp", delete=False,
        ) as handle:
            tmp_name = handle.name
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


# ---------------------------------------------------------------------------
# Retries
# ---------------------------------------------------------------------------
def retry_call(
    fn: Callable[[], T],
    *,
    attempts: int = 3,
    base_delay: float = 1.5,
    max_delay: float = 25.0,
    retry_if: Callable[[BaseException], bool] | None = None,
    max_retry_after: float = 45.0,
    label: str = "request",
) -> T:
    """Call ``fn`` with exponential backoff.

    By default only exceptions with a truthy ``retryable`` attribute are
    retried (TransientError / RateLimitedError). A RateLimitedError asking us
    to wait longer than ``max_retry_after`` is re-raised immediately: the
    pipeline will simply try again on the next scheduled run.
    """
    predicate = retry_if or (lambda exc: bool(getattr(exc, "retryable", False)))
    last_exc: BaseException | None = None
    for attempt in range(1, max(1, int(attempts)) + 1):
        try:
            return fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            last_exc = exc
            if not predicate(exc) or attempt >= attempts:
                break
            retry_after = getattr(exc, "retry_after", None)
            if retry_after is not None and float(retry_after) > max_retry_after:
                break
            wait = min(max_delay, base_delay * (2 ** (attempt - 1)))
            if retry_after is not None:
                wait = min(max_delay, max(wait, float(retry_after)))
            wait += random.uniform(0, 0.5)
            log.warning("%s failed (%s), retrying in %.1fs [%d/%d]", label, exc, wait, attempt, attempts)
            time.sleep(wait)
    assert last_exc is not None
    raise last_exc


def chunked(items: Iterable[T], size: int) -> Iterable[list[T]]:
    bucket: list[T] = []
    for item in items:
        bucket.append(item)
        if len(bucket) >= size:
            yield bucket
            bucket = []
    if bucket:
        yield bucket
