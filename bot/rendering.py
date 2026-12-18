"""Turn a Post (+ optional platform Variant) into plain text or bot HTML.

The HTML subset is the one shared by Telegram and Bale-like Bot APIs:
<b>, <i>, <a href>, <code>, <pre>, <blockquote>. Capabilities such as
<blockquote> or <pre> support are passed in by the adapter so a stricter
platform can degrade gracefully instead of failing the send.

Plain text is used for previews, assisted packs, X/Instagram (later parts)
and as the fallback when a platform rejects our HTML.
"""

from __future__ import annotations

import re
from typing import Any

from bot.models import Post, Variant, effective_blocks, effective_cta, effective_hashtags, effective_title
from bot.utils import escape_attr, escape_html, is_http_url

DEFAULT_SPLIT_LIMIT = 3800  # hard limits are usually 4096; keep headroom

SOURCE_LABELS = {"fa": "منبع", "en": "Source"}
POLL_ICON = "📊"

TAG_TOKEN_RE = re.compile(r"(<[^>]*>)")
TAG_NAME_RE = re.compile(r"</?\s*([A-Za-z][A-Za-z0-9-]*)")
VOID_TAGS = {"br"}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _cta_parts(cta: dict[str, Any] | None, language: str) -> tuple[str, str]:
    if not isinstance(cta, dict):
        return "", ""
    text = str(cta.get(f"text_{language}") or cta.get("text") or "").strip()
    url = str(cta.get("url") or "").strip()
    if not is_http_url(url):
        url = ""
    if not text and not url:
        return "", ""
    return text, url


def _source_parts(post: Post) -> tuple[str, str, str]:
    source = post.source if isinstance(post.source, dict) else {}
    url = str(source.get("url") or "").strip()
    if not is_http_url(url):
        return "", "", ""
    label = str(source.get("publisher") or source.get("title") or "").strip()
    prefix = SOURCE_LABELS.get(post.language, "Source")
    return prefix, label, url


def _poll_lines(block: dict[str, Any]) -> tuple[str, list[tuple[int, str]]]:
    question = str(block.get("question") or "").strip()
    options = [str(option).strip() for option in (block.get("options") or []) if str(option).strip()]
    return question, list(enumerate(options, start=1))


def _list_lines(block: dict[str, Any]) -> list[str]:
    items = [str(item).strip() for item in (block.get("items") or []) if str(item).strip()]
    ordered = bool(block.get("ordered", False))
    lines = []
    for index, item in enumerate(items, start=1):
        lines.append(f"{index}. {item}" if ordered else f"• {item}")
    return lines


# ---------------------------------------------------------------------------
# Plain text
# ---------------------------------------------------------------------------
def render_plain(
    post: Post,
    variant: Variant | None = None,
    *,
    signature: str = "",
    include_polls: bool = True,
    include_source: bool = True,
    include_cta: bool = True,
    include_hashtags: bool = True,
) -> str:
    """Readable plain text: title, blocks, credit, CTA, hashtags, signature."""
    parts: list[str] = []
    title = effective_title(post, variant)
    if title:
        parts.append(title)

    for block in effective_blocks(post, variant):
        kind = str(block.get("kind") or "paragraph")
        if kind == "paragraph":
            text = str(block.get("text") or "").strip()
            if text:
                parts.append(text)
        elif kind == "heading":
            text = str(block.get("text") or "").strip()
            if text:
                parts.append(text)
        elif kind == "list":
            lines = _list_lines(block)
            if lines:
                parts.append("\n".join(lines))
        elif kind == "code":
            text = str(block.get("text") or "").strip()
            if text:
                parts.append(text)
        elif kind == "quote":
            text = str(block.get("text") or "").strip()
            attribution = str(block.get("attribution") or "").strip()
            if text:
                line = f"«{text}»"
                if attribution:
                    line += f" — {attribution}"
                parts.append(line)
        elif kind == "poll":
            if include_polls:
                question, options = _poll_lines(block)
                if question:
                    lines = [f"{POLL_ICON} {question}"]
                    lines.extend(f"{index}. {option}" for index, option in options)
                    parts.append("\n".join(lines))

    prefix, label, url = _source_parts(post)
    if url and include_source:
        parts.append(f"🔗 {prefix}: {label + ' — ' if label else ''}{url}")

    cta_text, cta_url = _cta_parts(effective_cta(post, variant), post.language)
    if (cta_text or cta_url) and include_cta:
        parts.append(" ".join(part for part in (cta_text, cta_url) if part))

    hashtags = effective_hashtags(post, variant)
    if hashtags and include_hashtags:
        parts.append(" ".join(hashtags))

    if signature.strip():
        parts.append(signature.strip())

    return "\n\n".join(part for part in parts if part)


# ---------------------------------------------------------------------------
# Bot HTML
# ---------------------------------------------------------------------------
def render_html(
    post: Post,
    variant: Variant | None = None,
    *,
    signature: str = "",
    blockquote: bool = False,
    pre: bool = True,
    include_polls: bool = True,
) -> str:
    """HTML accepted by Telegram-like Bot APIs (parse_mode=HTML)."""
    parts: list[str] = []
    title = effective_title(post, variant)
    if title:
        parts.append(f"<b>{escape_html(title)}</b>")

    for block in effective_blocks(post, variant):
        kind = str(block.get("kind") or "paragraph")
        if kind == "paragraph":
            text = str(block.get("text") or "").strip()
            if text:
                parts.append(escape_html(text))
        elif kind == "heading":
            text = str(block.get("text") or "").strip()
            if text:
                parts.append(f"<b>{escape_html(text)}</b>")
        elif kind == "list":
            items = _list_lines(block)
            if items:
                parts.append(escape_html("\n".join(items)))
        elif kind == "code":
            text = str(block.get("text") or "").strip()
            if text:
                parts.append(f"<pre>{escape_html(text)}</pre>" if pre else escape_html(text))
        elif kind == "quote":
            text = str(block.get("text") or "").strip()
            attribution = str(block.get("attribution") or "").strip()
            if text:
                if blockquote:
                    html_quote = f"<blockquote>{escape_html(text)}</blockquote>"
                    if attribution:
                        html_quote += f"\n— {escape_html(attribution)}"
                    parts.append(html_quote)
                else:
                    html_quote = f"«{escape_html(text)}»"
                    if attribution:
                        html_quote += f" — {escape_html(attribution)}"
                    parts.append(html_quote)
        elif kind == "poll":
            if include_polls:
                question, options = _poll_lines(block)
                if question:
                    lines = [f"<b>{escape_html(POLL_ICON + ' ' + question)}</b>"]
                    lines.extend(escape_html(f"{index}. {option}") for index, option in options)
                    parts.append("\n".join(lines))

    prefix, label, url = _source_parts(post)
    if url:
        link_text = escape_html(label) if label else escape_html(prefix)
        parts.append(f'🔗 {escape_html(prefix)}: <a href="{escape_attr(url)}">{link_text}</a>')

    cta_text, cta_url = _cta_parts(effective_cta(post, variant), post.language)
    if cta_text or cta_url:
        line = escape_html(cta_text)
        if cta_url:
            link = f'<a href="{escape_attr(cta_url)}">{escape_html(cta_url)}</a>'
            line = f"{line} {link}".strip()
        if line:
            parts.append(line)

    hashtags = effective_hashtags(post, variant)
    if hashtags:
        parts.append(escape_html(" ".join(hashtags)))

    if signature.strip():
        parts.append(escape_html(signature.strip()))

    return "\n\n".join(part for part in parts if part)


# ---------------------------------------------------------------------------
# Tag-safe splitting for long messages
# ---------------------------------------------------------------------------
def _safe_cut(text: str, maxlen: int) -> int:
    if maxlen >= len(text):
        return len(text)
    cut = max(1, maxlen)
    # Never cut in the middle of an HTML entity like &amp;
    amp = text.rfind("&", 0, cut)
    semi = text.rfind(";", 0, cut)
    if amp > semi and (cut - amp) < 12:
        cut = amp
    for separator in ("\n\n", "\n", ". ", "! ", "? ", "؟ ", "، ", " "):
        index = text.rfind(separator, 0, cut)
        if index >= int(maxlen * 0.5):
            return index + len(separator)
    return max(1, cut)


def split_html(text: str, limit: int = DEFAULT_SPLIT_LIMIT) -> list[str]:
    """Split bot HTML into chunks <= limit raw chars without breaking tags.

    Raw chars include tag markup, so the visible length is always <= limit,
    which keeps us safely under platforms' visible-character limits.
    """
    text = text or ""
    if limit < 256:
        raise ValueError("limit is too small")
    if len(text) <= limit:
        return [text] if text.strip() else []

    chunks: list[str] = []
    buffer: list[str] = []
    size = 0
    stack: list[tuple[str, str]] = []

    def closing() -> str:
        return "".join(f"</{name}>" for name, _ in reversed(stack))

    def reopen() -> None:
        nonlocal buffer, size
        buffer = [tag for _, tag in stack]
        size = sum(len(tag) for tag in buffer)

    def flush() -> None:
        nonlocal buffer, size
        chunk = "".join(buffer) + closing()
        if chunk.strip():
            chunks.append(chunk)
        reopen()

    for token in TAG_TOKEN_RE.split(text):
        if not token:
            continue
        if token.startswith("<") and token.endswith(">"):
            match = TAG_NAME_RE.match(token)
            if not match:
                buffer.append(token)
                size += len(token)
                continue
            name = match.group(1).lower()
            if token.startswith("</"):
                for index in range(len(stack) - 1, -1, -1):
                    if stack[index][0] == name:
                        stack.pop(index)
                        break
                buffer.append(token)
                size += len(token)
            else:
                self_closing = token.rstrip().endswith("/>") or name in VOID_TAGS
                buffer.append(token)
                size += len(token)
                if not self_closing:
                    stack.append((name, token))
            continue

        remaining = token
        while remaining:
            reserve = len(closing()) + 8
            available = limit - size - reserve
            if available <= 40:
                flush()
                continue
            if len(remaining) <= available:
                buffer.append(remaining)
                size += len(remaining)
                remaining = ""
            else:
                cut = _safe_cut(remaining, available)
                buffer.append(remaining[:cut])
                size += cut
                remaining = remaining[cut:]
                flush()

    final = "".join(buffer) + closing()
    if final.strip():
        chunks.append(final)
    return chunks
