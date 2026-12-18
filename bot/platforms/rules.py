"""Dedicated publishing rules for the Part 3 platforms.

Pure formatting policy lives here so previews, assisted packs and live sends
all use the same text:

* **X**: plain text only, 280-character budget where every URL counts as 23
  characters (X's t.co rule). Longer posts are shortened at a word boundary
  with "…" while keeping the source/CTA URL when it fits. `focus_language`
  (default ``en``) limits X to one language to save free-tier quota.
* **Instagram**: plain caption up to 2200 characters, image(s) required (the
  adapter handles the media requirement). Links in captions are not
  clickable, so a warning is attached; long captions are trimmed at a word
  boundary.
* **Eitaa / Rubika**: Telegram-like plain rendering; the Bot API adapters add
  photos/HTML when their conservative feature flags allow it.

Nothing here touches the network, state or queue.
"""

from __future__ import annotations

import re
from typing import Any

from bot.config import Config
from bot.models import Post, Variant, effective_cta, effective_hashtags
from bot.rendering import render_plain
from bot.utils import is_http_url

URL_RE = re.compile(r"https?://[^\s]+")
X_URL_WEIGHT = 23

PLATFORM_ALIASES = {"twitter": "x", "ig": "instagram"}


def normalize_platform(name: str) -> str:
    value = str(name or "").strip().lower()
    return PLATFORM_ALIASES.get(value, value)


def platform_accepts_language(cfg: Config, platform: str, language: str) -> bool:
    """True unless the platform pins itself to other language(s) via focus_language."""
    pcfg = cfg.platform_cfg(normalize_platform(platform))
    focus = pcfg.get("focus_language")
    if isinstance(focus, (list, tuple, set)):
        allowed = {str(item).strip().lower() for item in focus if str(item).strip()}
        return not allowed or str(language or "").strip().lower() in allowed
    value = str(focus or "").strip().lower()
    if not value:
        return True
    allowed = {part.strip() for part in value.replace("|", ",").split(",") if part.strip()}
    return not allowed or str(language or "").strip().lower() in allowed


# ---------------------------------------------------------------------------
# X (Twitter)
# ---------------------------------------------------------------------------
def x_weighted_len(text: str) -> int:
    """X-style length: every http(s) URL counts as 23 chars regardless of size."""
    return len(URL_RE.sub(lambda _match: "x" * X_URL_WEIGHT, str(text or "")))


def _shorten_at_word(text: str, limit: int, suffix: str = "…") -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    budget = max(1, int(limit) - len(suffix))
    head = text[:budget]
    cut = max(head.rfind(" "), head.rfind("\n"))
    if cut >= budget // 2:
        head = head[:cut]
    return head.rstrip() + suffix if len(suffix) <= limit else head[:limit]


def _fit_words_to_weight(head: str, tail: str, limit: int) -> str:
    """Longest word-boundary prefix of head (with "…") that fits with tail."""
    if x_weighted_len((head + tail).strip()) <= limit:
        return head
    words = str(head or "").split()
    best = ""
    lo, hi = 0, len(words)
    while lo <= hi:
        mid = (lo + hi) // 2
        if mid <= 0:
            candidate = ""
        else:
            candidate = " ".join(words[:mid]).rstrip()
            if mid < len(words):
                candidate += "…"
        if x_weighted_len((candidate + tail).strip()) <= limit:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _hard_trim_weighted(text: str, limit: int) -> str:
    text = str(text or "")
    if x_weighted_len(text) <= limit:
        return text
    lo, hi = 0, len(text)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = text[:mid].rstrip()
        if mid < len(text):
            candidate = candidate.rstrip("… ") + "…"
        if x_weighted_len(candidate) <= limit:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    if best:
        return best
    return "…"[:limit]


def format_x_text(
    post: Post,
    variant: Variant | None = None,
    *,
    limit: int = 280,
    signature: str = "",
) -> tuple[str, list[str]]:
    """Return (tweet_text, warnings) within X's weighted character budget."""
    limit = max(1, int(limit))
    warnings: list[str] = []
    plain = render_plain(post, variant, signature=signature, include_polls=True)
    if x_weighted_len(plain) <= limit:
        return plain, warnings

    # Head = title + body blocks + polls (no source/CTA/hashtag tail).
    head = render_plain(
        post, variant, signature="", include_polls=True,
        include_source=False, include_cta=False, include_hashtags=False,
    )
    urls: list[str] = []
    source_url = str((post.source or {}).get("url") or "").strip()
    if is_http_url(source_url):
        urls.append(source_url)
    cta = effective_cta(post, variant) or {}
    cta_url = str(cta.get("url") or "").strip() if isinstance(cta, dict) else ""
    if is_http_url(cta_url) and cta_url not in urls:
        urls.append(cta_url)
    tags = " ".join(effective_hashtags(post, variant)).strip()
    url_line = "\n".join(urls)

    tail_candidates: list[str] = []
    combined_parts = [part for part in (url_line, tags) if part]
    if combined_parts:
        tail_candidates.append("\n".join(combined_parts))
    if url_line:
        tail_candidates.append(url_line)
    if tags:
        tail_candidates.append(tags)
    tail_candidates.append("")

    chosen = ""
    for tail in tail_candidates:
        tail_text = f"\n\n{tail}" if tail else ""
        fitted = _fit_words_to_weight(head, tail_text, limit)
        candidate = (fitted.rstrip() + tail_text).strip()
        if candidate and x_weighted_len(candidate) <= limit:
            chosen = candidate
            break
    if not chosen:
        chosen = _hard_trim_weighted(plain, limit)
    if x_weighted_len(plain) > limit:
        warnings.append(
            f"text shortened to fit X's {limit}-character limit (URLs count as {X_URL_WEIGHT} characters)"
        )
    return chosen, warnings


def _x_tokens(text: str) -> list[tuple[str, str]]:
    """Split text into (separator, word) tokens, preserving paragraph breaks."""
    pieces = re.split(r"(\s+)", str(text or ""))
    tokens: list[tuple[str, str]] = []
    sep = ""
    for piece in pieces:
        if not piece:
            continue
        if piece.isspace():
            if "\n\n" in piece:
                sep = "\n\n"
            elif "\n" in piece:
                sep = "\n"
            else:
                sep = " "
            continue
        tokens.append((sep if tokens else "", piece))
        sep = " "
    return tokens


def format_x_thread(
    post: Post,
    variant: Variant | None = None,
    *,
    limit: int = 280,
    max_parts: int = 4,
    signature: str = "",
) -> tuple[list[str], list[str]]:
    """Return (tweet_parts, warnings) for an X thread.

    The full text (including source/CTA/hashtags) is split at word/paragraph
    boundaries into at most ``max_parts`` tweets, each within X's weighted
    character limit (URLs count as 23). If the text does not fit, the tail is
    trimmed with an ellipsis and a warning is added. Every URL stays intact.
    """
    limit = max(1, int(limit))
    max_parts = max(1, int(max_parts))
    warnings: list[str] = []
    full = render_plain(post, variant, signature=signature, include_polls=True)
    if x_weighted_len(full) <= limit:
        return ([full] if full.strip() else []), warnings
    if max_parts <= 1:
        text, warn = format_x_text(post, variant, limit=limit, signature=signature)
        return ([text] if text.strip() else []), warn

    chunks: list[str] = []
    current = ""
    for sep, word in _x_tokens(full):
        trial = word if not current else f"{current}{sep or ' '}{word}"
        if x_weighted_len(trial) <= limit:
            current = trial
            continue
        if current.strip():
            chunks.append(current.strip())
        if x_weighted_len(word) > limit:
            current = _hard_trim_weighted(word, limit)
        else:
            current = word
    if current.strip():
        chunks.append(current.strip())
    # Defensive: enforce the limit on every part.
    chunks = [chunk if x_weighted_len(chunk) <= limit else _hard_trim_weighted(chunk, limit) for chunk in chunks if chunk.strip()]

    if len(chunks) > max_parts:
        kept = chunks[: max_parts - 1]
        rest = " ".join(chunks[max_parts - 1:]).strip()
        fitted = _fit_words_to_weight(rest, "…", limit)
        if fitted:
            last = fitted.rstrip("… ") + "…"
            if x_weighted_len(last) > limit:
                last = _hard_trim_weighted(last, limit)
        else:
            last = _hard_trim_weighted(rest, limit)
        if last.strip():
            kept.append(last)
        chunks = kept
        warnings.append(
            f"text shortened to fit X's {max_parts}-tweet thread cap ({limit}-character limit per tweet)"
        )
    if len(chunks) > 1:
        warnings.append(
            f"long post split into a {len(chunks)}-tweet thread (each part ≤ {limit} weighted characters)"
        )
    if not chunks:
        warnings.append("post is empty")
    return chunks, warnings


def format_x_for_platform(
    cfg: Config,
    post: Post,
    variant: Variant | None = None,
) -> tuple[list[str], list[str]]:
    """Format an X post as one tweet or a thread according to config."""
    pcfg = cfg.platform_cfg("x")
    try:
        limit = max(1, min(280, int(pcfg.get("max_message_chars") or 280)))
    except (TypeError, ValueError):
        limit = 280
    raw_threads = pcfg.get("threads_enabled", True)
    if isinstance(raw_threads, str):
        threads_enabled = raw_threads.strip().lower() not in ("0", "false", "no", "off")
    else:
        threads_enabled = bool(raw_threads)
    try:
        max_parts = max(1, min(10, int(pcfg.get("max_thread_parts") or 4)))
    except (TypeError, ValueError):
        max_parts = 4
    signature = str(cfg.get("channel.signature") or "")
    if threads_enabled and max_parts > 1:
        return format_x_thread(post, variant, limit=limit, max_parts=max_parts, signature=signature)
    text, warnings = format_x_text(post, variant, limit=limit, signature=signature)
    return ([text] if text.strip() else []), warnings


# ---------------------------------------------------------------------------
# Instagram
# ---------------------------------------------------------------------------
def format_instagram_caption(
    post: Post,
    variant: Variant | None = None,
    *,
    limit: int = 2200,
    signature: str = "",
) -> tuple[str, list[str]]:
    """Return (caption, warnings) for Instagram (no HTML, image required)."""
    limit = max(1, int(limit))
    warnings: list[str] = []
    text = render_plain(post, variant, signature=signature, include_polls=True)
    if len(text) > limit:
        text = _shorten_at_word(text, limit)
        warnings.append(f"caption shortened to fit Instagram's {limit}-character limit")
    if "http://" in text or "https://" in text:
        warnings.append("links are not clickable in Instagram captions (put the link in bio)")
    hashtags = effective_hashtags(post, variant)
    if len(hashtags) > 30:
        warnings.append("Instagram allows at most 30 hashtags; extra hashtags may be ignored")
    if not text.strip():
        warnings.append("caption is empty")
    return text, warnings


# ---------------------------------------------------------------------------
# Shared dispatch used by assisted packs
# ---------------------------------------------------------------------------
def platform_text(
    cfg: Config,
    platform: str,
    post: Post,
    variant: Variant | None = None,
) -> tuple[str, list[str]]:
    """Text ready for ``platform`` (also used for previews and assisted packs)."""
    name = normalize_platform(platform)
    signature = str(cfg.get("channel.signature") or "")
    if name == "x":
        parts, warnings = format_x_for_platform(cfg, post, variant)
        return "\n\n— — —\n\n".join(parts), warnings
    if name == "instagram":
        pcfg = cfg.platform_cfg(name)
        try:
            limit = max(100, min(2200, int(pcfg.get("max_message_chars") or 2200)))
        except (TypeError, ValueError):
            limit = 2200
        return format_instagram_caption(post, variant, limit=limit, signature=signature)
    return render_plain(post, variant, signature=signature, include_polls=True), []


def platform_requires_media(platform: str) -> bool:
    return normalize_platform(platform) == "instagram"


def media_public_url(cfg: Config, image_base_url: str, raw: str) -> str:
    """Map a local project media path onto a public URL prefix (or '')."""
    raw = str(raw or "").strip()
    if not raw or not image_base_url or not is_http_url(image_base_url):
        return ""
    from pathlib import Path
    from urllib.parse import quote, urljoin

    path = Path(raw)
    if not path.is_absolute():
        path = cfg.root / path
    try:
        relative = path.resolve().relative_to(cfg.root.resolve()).as_posix()
    except (ValueError, OSError):
        return ""
    base = image_base_url if image_base_url.endswith("/") else image_base_url + "/"
    return urljoin(base, quote(relative, safe="/"))
