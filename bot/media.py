"""Brand card builder + optional Playwright renderer (Part 2 media).

HTML/CSS is generated in Python from data/brand.yaml (colors, fonts, sizes,
watermark) and is fully unit-testable without a browser. Real PNG/JPEG
rendering uses Playwright + Chromium lazily; when Playwright or fonts are
missing the pipeline degrades cleanly (text-only post, or ``needs_image`` when
``media.required: true``).

Fonts are embedded as base64 data URIs so Chromium can render offline without
file:// access. Missing font files fall back to system fonts plus a warning.
"""

from __future__ import annotations

import base64
import html
import logging
import mimetypes
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from bot.config import Config
from bot.models import Post
from bot.tools_kb import ToolsKB
from bot.utils import ensure_aware, is_http_url, normalize_ws, truncate, utcnow

log = logging.getLogger(__name__)

DEFAULT_COLORS = {
    "background": "#0E1116",
    "surface": "#161B22",
    "primary": "#F5B841",
    "accent": "#4CC9F0",
    "text": "#F4F1EA",
    "muted": "#8B949E",
    "success": "#3FB950",
    "warning": "#D29922",
    "danger": "#F85149",
}
DEFAULT_SIZES = {
    "quote_card": (1080, 1080),
    "tip_card": (1080, 1350),
    "tool_of_day": (1080, 1080),
    "carousel_cover": (1080, 1350),
    "carousel_slide": (1080, 1350),
    "cta_card": (1080, 1080),
    "carousel_cta": (1080, 1350),
}
SUPPORTED_TEMPLATES = tuple(DEFAULT_SIZES)
TEMPLATE_BY_TYPE = {
    "tool_of_day": "tool_of_day",
    "tutorial": "tip_card",
    "guide": "tip_card",
    "challenge": "tip_card",
    "short_tip": "quote_card",
    "explainer": "quote_card",
    "comparison": "quote_card",
    "news": "quote_card",
}
ACCESS_BADGES = {
    "fa": {
        "free": "دسترسی تأییدشده: آزاد",
        "vpn": "دسترسی تأییدشده: نیاز به VPN",
        "sanctioned": "دسترسی تأییدشده: تحریم‌شده",
        "blocked": "دسترسی تأییدشده: مسدود",
        "unknown": "وضعیت دسترسی: بررسی شود",
    },
    "en": {
        "free": "Verified access: available",
        "vpn": "Verified access: VPN needed",
        "sanctioned": "Verified access: sanctioned",
        "blocked": "Verified access: blocked",
        "unknown": "Access status: verify before relying on it",
    },
}
LABELS = {
    "fa": {
        "brand": "لومینا", "quote": "ایدهٔ کلیدی", "steps": "قدم‌های عملی", "tool": "ابزار روز",
        "cover": "راهنمای کاربردی", "slide": "اسلاید", "cta": "قدم بعدی",
        "carousel_cta": "جمع‌بندی و قدم بعدی",
        "cta_fallback": "برای آموزش‌های کاربردی هوش مصنوعی، همراه لومینا باش.",
    },
    "en": {
        "brand": "Lumina", "quote": "Key idea", "steps": "Practical steps", "tool": "Tool of the day",
        "cover": "Practical guide", "slide": "Slide", "cta": "Next step",
        "carousel_cta": "Wrap-up and next step",
        "cta_fallback": "Follow Lumina for practical AI guides.",
    },
}


# ---------------------------------------------------------------------------
# Brand tokens / fonts
# ---------------------------------------------------------------------------
def load_brand(cfg: Config) -> dict[str, Any]:
    path = cfg.path("brand")
    data: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception as exc:  # noqa: BLE001 - fall back to defaults on malformed brand file
            log.warning("Could not read brand file %s: %s", path, exc)
    colors = dict(DEFAULT_COLORS)
    raw_colors = data.get("colors")
    if isinstance(raw_colors, dict):
        for key, value in raw_colors.items():
            text = str(value or "").strip()
            if text.startswith("#") and len(text) in (4, 7):
                colors[str(key)] = text
    templates: dict[str, dict[str, Any]] = {}
    for template_id, (width, height) in DEFAULT_SIZES.items():
        templates[template_id] = {"id": template_id, "size": [width, height]}
    for raw in data.get("templates") or []:
        if not isinstance(raw, dict):
            continue
        template_id = str(raw.get("id") or "").strip()
        if not template_id:
            continue
        size = raw.get("size")
        if isinstance(size, (list, tuple)) and len(size) == 2:
            try:
                templates[template_id] = {"id": template_id, "size": [int(size[0]), int(size[1])]}
            except (TypeError, ValueError):
                pass
    fonts = data.get("fonts") if isinstance(data.get("fonts"), dict) else {}
    watermark = data.get("watermark") if isinstance(data.get("watermark"), dict) else {}
    logo = data.get("logo") if isinstance(data.get("logo"), dict) else {}
    return {
        "raw": data,
        "name": str(data.get("name") or cfg.name or "Lumina"),
        "name_fa": str(data.get("name_fa") or "لومینا"),
        "tagline_fa": str(data.get("tagline_fa") or "امروز یاد بگیر، فردا جلو باش"),
        "tagline_en": str(data.get("tagline_en") or "Learn today, stay ahead tomorrow"),
        "colors": colors,
        "fonts": fonts,
        "templates": templates,
        "watermark": {"text": str(watermark.get("text") or "Lumina | لومینا"), "show_social_handle": str(watermark.get("show_social_handle") or "")},
        "logo": {"text": str(logo.get("text") or "Lumina"), "text_fa": str(logo.get("text_fa") or "لومینا")},
    }


def _resolve_project_path(cfg: Config, value: Any) -> Path | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    return path if path.is_absolute() else (cfg.root / path)


def selected_font(cfg: Config, brand: dict[str, Any], language: str) -> dict[str, Any]:
    lang = "fa" if language == "fa" else "en"
    raw = brand.get("fonts", {}).get(lang) if isinstance(brand.get("fonts"), dict) else {}
    raw = raw if isinstance(raw, dict) else {}
    regular = _resolve_project_path(cfg, raw.get("file"))
    bold = _resolve_project_path(cfg, raw.get("bold_file"))
    family = str(raw.get("family") or ("Vazirmatn" if lang == "fa" else "Inter"))
    return {
        "language": lang,
        "family": family,
        "regular": regular if regular and regular.exists() and regular.is_file() else None,
        "bold": bold if bold and bold.exists() and bold.is_file() else None,
        "configured_regular": str(raw.get("file") or ""),
    }


def fonts_ready(cfg: Config, brand: dict[str, Any] | None = None) -> bool:
    brand = brand or load_brand(cfg)
    for lang in ("fa", "en"):
        info = selected_font(cfg, brand, lang)
        if info["regular"] is None:
            return False
    return True


def font_warnings(cfg: Config, brand: dict[str, Any], language: str) -> list[str]:
    info = selected_font(cfg, brand, language)
    warnings: list[str] = []
    if info["regular"] is None:
        warnings.append(f"brand font for {language} is missing ({info['configured_regular'] or 'not configured'}); using system fallback")
    if info["bold"] is None:
        warnings.append(f"bold brand font for {language} is missing; using regular weight fallback")
    return warnings


def _font_face_css(cfg: Config, brand: dict[str, Any], language: str, warnings: list[str]) -> tuple[str, str]:
    info = selected_font(cfg, brand, language)
    family = "LuminaBrandFont"
    faces: list[str] = []
    for weight, path in ((400, info["regular"]), (700, info["bold"] or info["regular"])):
        if path is None:
            continue
        mime = mimetypes.guess_type(path.name)[0] or "font/ttf"
        try:
            encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        except OSError as exc:
            warnings.append(f"could not read font {path.name}: {exc}")
            continue
        fmt = "woff2" if path.suffix.lower() == ".woff2" else ("opentype" if path.suffix.lower() == ".otf" else "truetype")
        faces.append(
            f"@font-face {{ font-family: '{family}'; font-style: normal; font-weight: {weight}; "
            f"src: url('data:{mime};base64,{encoded}') format('{fmt}'); }}"
        )
    warnings.extend(font_warnings(cfg, brand, language))
    fallback = "'Tahoma', 'DejaVu Sans', sans-serif" if language == "fa" else "'Segoe UI', 'DejaVu Sans', sans-serif"
    stack = f"'{family}', {fallback}" if faces else fallback
    return "\n".join(faces), stack


# ---------------------------------------------------------------------------
# Content extraction for cards
# ---------------------------------------------------------------------------
def _blocks_of(post: Post, kind: str) -> list[dict[str, Any]]:
    return [block for block in (post.body_blocks or []) if isinstance(block, dict) and str(block.get("kind") or "") == kind]


def _plain_block_text(block: dict[str, Any]) -> str:
    if not isinstance(block, dict):
        return ""
    kind = str(block.get("kind") or "")
    if kind == "list":
        return " ".join(str(item).strip() for item in (block.get("items") or []) if str(item).strip())
    if kind == "poll":
        return normalize_ws(str(block.get("question") or ""))
    return normalize_ws(str(block.get("text") or ""))


def _first_meaningful_paragraph(post: Post) -> str:
    for block in post.body_blocks or []:
        if not isinstance(block, dict):
            continue
        if str(block.get("kind") or "") in ("paragraph", "heading", "quote"):
            text = normalize_ws(str(block.get("text") or ""))
            if text:
                return text
    return normalize_ws(post.title)


def _steps(post: Post, limit: int = 5) -> list[str]:
    for block in _blocks_of(post, "list"):
        items = [normalize_ws(str(item)) for item in (block.get("items") or []) if str(item).strip()]
        if items:
            return [truncate(item, 180) for item in items[:limit]]
    # Fall back to paragraphs/headings after the title-like first block.
    steps: list[str] = []
    for block in post.body_blocks or []:
        if not isinstance(block, dict):
            continue
        kind = str(block.get("kind") or "")
        if kind in ("paragraph", "quote", "heading", "code"):
            text = normalize_ws(str(block.get("text") or ""))
            if text:
                steps.append(truncate(text, 180))
        if len(steps) >= limit:
            break
    return steps or [truncate(normalize_ws(post.title), 180)]


def _quote_data(post: Post) -> tuple[str, str]:
    quotes = _blocks_of(post, "quote")
    for block in quotes:
        text = normalize_ws(str(block.get("text") or ""))
        if text:
            return text, normalize_ws(str(block.get("attribution") or ""))
    first = _first_meaningful_paragraph(post)
    return first or normalize_ws(post.title), ""


def _tool_badge(cfg: Config, post: Post, kb: ToolsKB, now: datetime) -> tuple[str, str, str]:
    language = "fa" if post.language == "fa" else "en"
    names = post.entities or []
    tool = kb.find(names[0]) if names else None
    if tool is None:
        for candidate in names:
            tool = kb.find(candidate)
            if tool:
                break
    if tool is None:
        return "", ACCESS_BADGES[language]["unknown"], "muted"
    name = str(tool.get("name_fa") if language == "fa" and tool.get("name_fa") else tool.get("name") or "")
    access = str(tool.get("access_iran") or "unknown").lower()
    if kb.is_access_verified(tool, now) and access in ACCESS_BADGES[language]:
        badge = ACCESS_BADGES[language][access]
        color = "success" if access == "free" else ("warning" if access == "vpn" else "danger")
        return name, badge, color
    return name, ACCESS_BADGES[language]["unknown"], "warning"


# ---------------------------------------------------------------------------
# HTML templates
# ---------------------------------------------------------------------------
def _base_css(width: int, height: int, colors: dict[str, str], font_stack: str, direction: str) -> str:
    return f"""
    @page {{ size: {width}px {height}px; margin: 0; }}
    * {{ box-sizing: border-box; }}
    html, body {{ margin: 0; padding: 0; width: {width}px; height: {height}px; overflow: hidden; background: {colors['background']}; }}
    body {{ font-family: {font_stack}; color: {colors['text']}; direction: {direction}; }}
    .card {{
      position: relative; width: {width}px; height: {height}px; padding: 72px 76px 70px;
      background:
        radial-gradient(circle at 88% 8%, {colors['primary']}22 0, transparent 34%),
        radial-gradient(circle at 8% 92%, {colors['accent']}1f 0, transparent 36%),
        linear-gradient(160deg, {colors['background']} 0%, {colors['surface']} 100%);
      display: flex; flex-direction: column; overflow: hidden;
    }}
    .card::before {{
      content: ""; position: absolute; inset: 26px; border: 2px solid {colors['primary']}55; border-radius: 36px; pointer-events: none;
    }}
    .top {{ display: flex; align-items: center; justify-content: space-between; gap: 24px; margin-bottom: 34px; }}
    .brand {{ display: flex; align-items: center; gap: 18px; }}
    .dot {{ width: 22px; height: 22px; border-radius: 50%; background: {colors['primary']}; box-shadow: 0 0 0 8px {colors['primary']}22; }}
    .brand-name {{ font-weight: 700; font-size: 34px; letter-spacing: 0.5px; }}
    .kicker {{ font-size: 25px; color: {colors['accent']}; background: {colors['accent']}14; border: 1px solid {colors['accent']}44; padding: 10px 22px; border-radius: 999px; }}
    .content {{ flex: 1; display: flex; flex-direction: column; justify-content: center; gap: 30px; min-height: 0; }}
    .title {{ font-weight: 700; font-size: 54px; line-height: 1.35; margin: 0; color: {colors['text']}; }}
    .title.hero {{ font-size: 62px; line-height: 1.38; }}
    .quote-mark {{ font-size: 120px; line-height: 0.8; color: {colors['primary']}; height: 62px; font-weight: 700; }}
    .quote {{ font-weight: 700; font-size: 58px; line-height: 1.55; margin: 0; color: {colors['text']}; }}
    .quote.small {{ font-size: 48px; line-height: 1.55; }}
    .attribution {{ font-size: 28px; color: {colors['muted']}; margin-top: 6px; }}
    .body-text {{ font-size: 34px; line-height: 1.75; color: {colors['text']}dd; margin: 0; }}
    .steps {{ display: flex; flex-direction: column; gap: 22px; margin-top: 8px; }}
    .step {{ display: flex; align-items: flex-start; gap: 22px; background: {colors['surface']}cc; border: 1px solid {colors['muted']}33; border-radius: 24px; padding: 22px 26px; }}
    .step-num {{ flex: 0 0 auto; width: 52px; height: 52px; border-radius: 16px; background: {colors['primary']}; color: {colors['background']}; font-weight: 700; font-size: 30px; display: flex; align-items: center; justify-content: center; }}
    .step-text {{ font-size: 30px; line-height: 1.6; color: {colors['text']}; }}
    .tool-name {{ font-weight: 700; font-size: 76px; line-height: 1.25; margin: 0; color: {colors['primary']}; direction: ltr; text-align: {('right' if direction == 'rtl' else 'left')}; }}
    .tool-desc {{ font-size: 35px; line-height: 1.7; color: {colors['text']}; margin: 0; }}
    .badge-row {{ display: flex; gap: 14px; flex-wrap: wrap; margin-top: 10px; }}
    .badge {{ display: inline-flex; align-items: center; font-size: 25px; font-weight: 700; padding: 12px 22px; border-radius: 999px; border: 1px solid currentColor; }}
    .badge.success {{ color: {colors['success']}; background: {colors['success']}14; }}
    .badge.warning {{ color: {colors['warning']}; background: {colors['warning']}14; }}
    .badge.danger {{ color: {colors['danger']}; background: {colors['danger']}14; }}
    .badge.muted {{ color: {colors['muted']}; background: {colors['muted']}14; }}
    .footer {{ display: flex; justify-content: space-between; align-items: center; gap: 24px; padding-top: 24px; margin-top: 26px; border-top: 1px solid {colors['muted']}33; font-size: 24px; color: {colors['muted']}; }}
    .footer .tagline {{ color: {colors['text']}aa; }}
    .slide-no {{ font-weight: 700; color: {colors['primary']}; }}
    """


def _document(*, width: int, height: int, css: str, body: str) -> str:
    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width={width}, initial-scale=1">
<style>{css}</style>
</head>
<body>
{body}
</body>
</html>
"""


def _header_html(brand: dict[str, Any], language: str, kicker: str) -> str:
    labels = LABELS[language]
    name = brand["name_fa"] if language == "fa" else brand["name"]
    return (
        '<div class="top">'
        f'<div class="brand"><span class="dot"></span><span class="brand-name">{html.escape(name)}</span></div>'
        f'<div class="kicker">{html.escape(kicker or labels["brand"])}</div>'
        '</div>'
    )


def _footer_html(brand: dict[str, Any], language: str, extra: str = "") -> str:
    watermark = brand["watermark"]["text"]
    handle = brand["watermark"].get("show_social_handle") or ""
    if handle:
        watermark = f"{watermark} · {handle}"
    tagline = brand["tagline_fa"] if language == "fa" else brand["tagline_en"]
    return (
        '<div class="footer">'
        f'<span class="tagline">{html.escape(tagline)}</span>'
        f'<span>{html.escape(extra)}{html.escape(extra and " · ")}{html.escape(watermark)}</span>'
        '</div>'
    )


def _card_shell(*, width: int, height: int, direction: str, colors: dict[str, str], font_stack: str, faces_css: str, inner: str) -> str:
    css = faces_css + "\n" + _base_css(width, height, colors, font_stack, direction)
    body = f'<div class="card">{inner}</div>'
    return _document(width=width, height=height, css=css, body=body)


def _template_quote(post: Post, brand: dict[str, Any], language: str, width: int, height: int, colors: dict[str, str], font_stack: str, faces_css: str) -> str:
    labels = LABELS[language]
    quote_text, attribution = _quote_data(post)
    quote_class = "quote" if len(quote_text) <= 150 else "quote small"
    attribution_html = f'<div class="attribution">{html.escape(attribution)}</div>' if attribution else ""
    inner = (
        _header_html(brand, language, labels["quote"])
        + '<div class="content">'
        + '<div class="quote-mark">”</div>'
        + f'<div class="{quote_class}">{html.escape(quote_text)}</div>'
        + attribution_html
        + '</div>'
        + _footer_html(brand, language, post.title and truncate(post.title, 60) or "")
    )
    direction = "rtl" if language == "fa" else "ltr"
    return _card_shell(width=width, height=height, direction=direction, colors=colors, font_stack=font_stack, faces_css=faces_css, inner=inner)


def _template_tip(post: Post, brand: dict[str, Any], language: str, width: int, height: int, colors: dict[str, str], font_stack: str, faces_css: str) -> str:
    labels = LABELS[language]
    steps = _steps(post)
    steps_html = "".join(
        f'<div class="step"><div class="step-num">{index}</div><div class="step-text">{html.escape(step)}</div></div>'
        for index, step in enumerate(steps, start=1)
    )
    title = normalize_ws(post.title) or labels["steps"]
    inner = (
        _header_html(brand, language, labels["steps"])
        + '<div class="content">'
        + f'<h1 class="title">{html.escape(truncate(title, 110))}</h1>'
        + f'<div class="steps">{steps_html}</div>'
        + '</div>'
        + _footer_html(brand, language)
    )
    direction = "rtl" if language == "fa" else "ltr"
    return _card_shell(width=width, height=height, direction=direction, colors=colors, font_stack=font_stack, faces_css=faces_css, inner=inner)


def _template_tool(post: Post, brand: dict[str, Any], language: str, width: int, height: int, colors: dict[str, str], font_stack: str, faces_css: str, cfg: Config, kb: ToolsKB, now: datetime) -> str:
    labels = LABELS[language]
    kb_name, badge, badge_color = _tool_badge(cfg, post, kb, now)
    tool_name = kb_name or (post.entities[0] if post.entities else (post.title if language == "fa" else post.title))
    tool_name = normalize_ws(tool_name) or labels["tool"]
    first = _first_meaningful_paragraph(post)
    description = first if first and first != post.title else normalize_ws(post.title)
    inner = (
        _header_html(brand, language, labels["tool"])
        + '<div class="content">'
        + f'<h1 class="tool-name">{html.escape(truncate(tool_name, 50))}</h1>'
        + f'<p class="tool-desc">{html.escape(truncate(description, 280))}</p>'
        + f'<div class="badge-row"><span class="badge {badge_color}">{html.escape(badge)}</span></div>'
        + '</div>'
        + _footer_html(brand, language)
    )
    direction = "rtl" if language == "fa" else "ltr"
    return _card_shell(width=width, height=height, direction=direction, colors=colors, font_stack=font_stack, faces_css=faces_css, inner=inner)


def _template_carousel_cover(post: Post, brand: dict[str, Any], language: str, width: int, height: int, colors: dict[str, str], font_stack: str, faces_css: str, slide_count: int = 0) -> str:
    labels = LABELS[language]
    title = normalize_ws(post.title) or labels["cover"]
    subtitle = _first_meaningful_paragraph(post)
    if subtitle == title:
        subtitle = ""
    inner = (
        _header_html(brand, language, labels["cover"])
        + '<div class="content">'
        + f'<h1 class="title hero">{html.escape(truncate(title, 120))}</h1>'
        + (f'<p class="body-text">{html.escape(truncate(subtitle, 220))}</p>' if subtitle else "")
        + '</div>'
        + _footer_html(brand, language, f"{slide_count} {labels['slide']}" if slide_count else "")
    )
    direction = "rtl" if language == "fa" else "ltr"
    return _card_shell(width=width, height=height, direction=direction, colors=colors, font_stack=font_stack, faces_css=faces_css, inner=inner)


def _template_carousel_slide(post: Post, brand: dict[str, Any], language: str, width: int, height: int, colors: dict[str, str], font_stack: str, faces_css: str, *, slide_index: int = 1, slide_text: str = "", slide_total: int = 1) -> str:
    labels = LABELS[language]
    title = normalize_ws(post.title) or labels["slide"]
    text = normalize_ws(slide_text) or _first_meaningful_paragraph(post)
    inner = (
        _header_html(brand, language, f"{labels['slide']} {slide_index}")
        + '<div class="content">'
        + f'<h1 class="title">{html.escape(truncate(title, 100))}</h1>'
        + f'<p class="quote small">{html.escape(truncate(text, 360))}</p>'
        + '</div>'
        + _footer_html(brand, language, f"{slide_index} / {slide_total}")
    )
    direction = "rtl" if language == "fa" else "ltr"
    return _card_shell(width=width, height=height, direction=direction, colors=colors, font_stack=font_stack, faces_css=faces_css, inner=inner)


def _cta_content(post: Post, language: str) -> tuple[str, str]:
    """CTA text + safe URL for the CTA templates (never a REPLACE_ME link)."""
    labels = LABELS[language]
    cta = post.cta if isinstance(post.cta, dict) else {}
    text = str(cta.get(f"text_{language}") or cta.get("text") or "").strip()
    url = str(cta.get("url") or "").strip()
    if not url or "REPLACE_ME" in url.upper() or not is_http_url(url):
        url = ""
    if not text:
        text = labels["cta_fallback"]
    return text, url


def _template_cta(post: Post, brand: dict[str, Any], language: str, width: int, height: int, colors: dict[str, str], font_stack: str, faces_css: str) -> str:
    labels = LABELS[language]
    cta_text, cta_url = _cta_content(post, language)
    title = normalize_ws(post.title) or labels["cta"]
    url_html = f'<div class="attribution" dir="ltr">{html.escape(cta_url)}</div>' if cta_url else ""
    inner = (
        _header_html(brand, language, labels["cta"])
        + '<div class="content">'
        + f'<h1 class="title">{html.escape(truncate(title, 110))}</h1>'
        + '<div class="quote-mark">→</div>'
        + f'<p class="quote small">{html.escape(truncate(cta_text, 260))}</p>'
        + url_html
        + '</div>'
        + _footer_html(brand, language)
    )
    direction = "rtl" if language == "fa" else "ltr"
    return _card_shell(width=width, height=height, direction=direction, colors=colors, font_stack=font_stack, faces_css=faces_css, inner=inner)


def _template_carousel_cta(post: Post, brand: dict[str, Any], language: str, width: int, height: int, colors: dict[str, str], font_stack: str, faces_css: str, slide_total: int = 0) -> str:
    labels = LABELS[language]
    cta_text, cta_url = _cta_content(post, language)
    title = normalize_ws(post.title) or labels["carousel_cta"]
    url_html = f'<div class="attribution" dir="ltr">{html.escape(cta_url)}</div>' if cta_url else ""
    extra = f"{slide_total} {labels['slide']} + CTA" if slide_total else "CTA"
    inner = (
        _header_html(brand, language, labels["carousel_cta"])
        + '<div class="content">'
        + f'<h1 class="title">{html.escape(truncate(title, 100))}</h1>'
        + f'<p class="quote small">{html.escape(truncate(cta_text, 280))}</p>'
        + url_html
        + '</div>'
        + _footer_html(brand, language, extra)
    )
    direction = "rtl" if language == "fa" else "ltr"
    return _card_shell(width=width, height=height, direction=direction, colors=colors, font_stack=font_stack, faces_css=faces_css, inner=inner)


def choose_template(cfg: Config, post: Post, media_hint: str = "") -> str:
    hint = str(media_hint or "").strip()
    if hint in SUPPORTED_TEMPLATES or hint == "carousel":
        return hint
    mapped = TEMPLATE_BY_TYPE.get(str(post.type or ""))
    if mapped:
        return mapped
    default = str(cfg.get("media.default_template") or "quote_card")
    return default if default in SUPPORTED_TEMPLATES else "quote_card"


def build_cards(
    post: Post,
    template_id: str,
    brand: dict[str, Any],
    *,
    cfg: Config,
    language: str | None = None,
    kb: ToolsKB | None = None,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Build one or more card HTML documents. Returns (cards, warnings)."""
    cfg_lang = "fa" if (language or post.language) == "fa" else "en"
    now = ensure_aware(now or utcnow())
    kb = kb if kb is not None else ToolsKB.load(cfg.path("tools"))
    template = template_id if (template_id in SUPPORTED_TEMPLATES or template_id == "carousel") else "quote_card"
    warnings: list[str] = []
    faces_css, font_stack = _font_face_css(cfg, brand, cfg_lang, warnings)
    colors = brand["colors"]
    out: list[dict[str, Any]] = []

    def add(name: str, tmpl: str, html_text: str, size: tuple[int, int]) -> None:
        out.append({"name": name, "template": tmpl, "html": html_text, "width": size[0], "height": size[1]})

    def size_of(tmpl: str) -> tuple[int, int]:
        raw = brand.get("templates", {}).get(tmpl, {}).get("size", DEFAULT_SIZES.get(tmpl, (1080, 1080)))
        return int(raw[0]), int(raw[1])

    if template == "carousel":
        cover_w, cover_h = size_of("carousel_cover")
        slide_w, slide_h = size_of("carousel_slide")
        slides = _steps(post, limit=5)
        add("cover", "carousel_cover", _template_carousel_cover(post, brand, cfg_lang, cover_w, cover_h, colors, font_stack, faces_css, len(slides)), (cover_w, cover_h))
        for index, slide_text in enumerate(slides, start=1):
            add(
                f"slide_{index}", "carousel_slide",
                _template_carousel_slide(post, brand, cfg_lang, slide_w, slide_h, colors, font_stack, faces_css, slide_index=index, slide_text=slide_text, slide_total=len(slides)),
                (slide_w, slide_h),
            )
        cta_w, cta_h = size_of("carousel_cta")
        add(
            "cta", "carousel_cta",
            _template_carousel_cta(post, brand, cfg_lang, cta_w, cta_h, colors, font_stack, faces_css, slide_total=len(slides)),
            (cta_w, cta_h),
        )
        return out, warnings

    width, height = size_of(template)
    if template == "quote_card":
        html_text = _template_quote(post, brand, cfg_lang, width, height, colors, font_stack, faces_css)
    elif template == "tip_card":
        html_text = _template_tip(post, brand, cfg_lang, width, height, colors, font_stack, faces_css)
    elif template == "tool_of_day":
        html_text = _template_tool(post, brand, cfg_lang, width, height, colors, font_stack, faces_css, cfg, kb, now)
    elif template == "carousel_cover":
        html_text = _template_carousel_cover(post, brand, cfg_lang, width, height, colors, font_stack, faces_css, len(_steps(post)))
    elif template == "carousel_slide":
        steps = _steps(post)
        html_text = _template_carousel_slide(post, brand, cfg_lang, width, height, colors, font_stack, faces_css, slide_index=1, slide_text=steps[0] if steps else "", slide_total=max(1, len(steps)))
    elif template == "cta_card":
        html_text = _template_cta(post, brand, cfg_lang, width, height, colors, font_stack, faces_css)
    elif template == "carousel_cta":
        html_text = _template_carousel_cta(post, brand, cfg_lang, width, height, colors, font_stack, faces_css, slide_total=len(_steps(post)))
    else:  # pragma: no cover - guarded above
        html_text = _template_quote(post, brand, cfg_lang, width, height, colors, font_stack, faces_css)
        template = "quote_card"
    add(template, template, html_text, (width, height))
    return out, warnings


# ---------------------------------------------------------------------------
# Playwright rendering
# ---------------------------------------------------------------------------
class PlaywrightRenderer:
    name = "playwright"

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    @staticmethod
    def available() -> tuple[bool, str]:
        try:
            import playwright  # type: ignore  # noqa: F401
            from playwright.sync_api import sync_playwright  # type: ignore  # noqa: F401
        except Exception as exc:  # noqa: BLE001 - optional dependency
            return False, f"Playwright is not installed ({type(exc).__name__}); install requirements-content.txt and run 'python -m playwright install chromium'"
        return True, ""

    def render_cards(self, cards: list[dict[str, Any]], out_dir: Path, image_type: str = "png") -> list[Path]:
        from playwright.sync_api import sync_playwright  # type: ignore

        timeout_ms = max(1000, int(self.cfg.get_float("media.browser_timeout_seconds", 30) * 1000))
        out_dir.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            try:
                for card in cards:
                    page = browser.new_page(viewport={"width": card["width"], "height": card["height"]}, device_scale_factor=1)
                    try:
                        page.set_content(card["html"], wait_until="load", timeout=timeout_ms)
                        try:
                            page.evaluate("document.fonts && document.fonts.ready ? document.fonts.ready.then(() => true) : true")
                        except Exception:  # noqa: BLE001 - font readiness is best-effort
                            pass
                        target = out_dir / f"{card['name']}.{image_type}"
                        screenshot_kwargs: dict[str, Any] = {"path": str(target), "type": "jpeg" if image_type == "jpeg" else "png"}
                        if image_type == "jpeg":
                            screenshot_kwargs["quality"] = 92
                        page.screenshot(**screenshot_kwargs)
                        written.append(target)
                    finally:
                        page.close()
            finally:
                browser.close()
        return written


def _relative_or_absolute(cfg: Config, path: Path) -> str:
    try:
        return path.resolve().relative_to(cfg.root.resolve()).as_posix()
    except (ValueError, OSError):
        return str(path)


def render_post_media(
    cfg: Config,
    post: Post,
    *,
    template_id: str | None = None,
    media_hint: str = "",
    kb: ToolsKB | None = None,
    br: dict[str, Any] | None = None,
    renderer: Any = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Render a post's card(s). Returns a plain dict (safe to log/store).

    result keys: ok, skipped, dry_run, template, files (relative paths),
    media (ready for Post.media), warnings, error.
    """
    now = ensure_aware(now or utcnow())
    template = template_id or choose_template(cfg, post, media_hint)
    result: dict[str, Any] = {
        "ok": False, "skipped": False, "dry_run": bool(dry_run), "template": template,
        "files": [], "media": [], "warnings": [], "error": "",
    }
    if not cfg.get_bool("media.enabled", True):
        result["skipped"] = True
        result["warnings"].append("media.enabled is false; skipping card rendering")
        return result
    brand = br or load_brand(cfg)
    if cfg.get_bool("media.require_fonts", False) and not fonts_ready(cfg, brand):
        result["skipped"] = True
        result["error"] = "brand font files are missing (media.require_fonts is true)"
        return result
    cards, warnings = build_cards(post, template, brand, cfg=cfg, kb=kb, now=now)
    result["warnings"].extend(warnings)
    result["cards_count"] = len(cards)
    if dry_run:
        result["skipped"] = True
        result["dry_run"] = True
        return result

    chosen = renderer
    if chosen is None:
        chosen = PlaywrightRenderer(cfg)
        available, reason = chosen.available()
        if not available:
            result["error"] = reason
            return result
    out_root = Path(cfg.get("media.output_dir") or "media/generated")
    if not out_root.is_absolute():
        out_root = cfg.root / out_root
    out_dir = out_root / post.id
    image_type = str(cfg.get("media.image_type") or "png").lower()
    if image_type not in ("png", "jpeg", "jpg"):
        image_type = "png"
    if image_type == "jpg":
        image_type = "jpeg"
    try:
        files = chosen.render_cards(cards, out_dir, image_type)
    except Exception as exc:  # noqa: BLE001 - rendering failure must not crash content run
        result["error"] = f"render failed: {type(exc).__name__}: {truncate(str(exc), 220)}"
        return result

    media_entries: list[dict[str, Any]] = []
    rel_files: list[str] = []
    card_by_name = {card["name"]: card for card in cards}
    for path_like in files or []:
        path = Path(path_like)
        if not path.exists() or path.stat().st_size <= 0:
            result["warnings"].append(f"rendered file missing/empty: {path}")
            continue
        rel = _relative_or_absolute(cfg, path)
        rel_files.append(rel)
        card = card_by_name.get(path.stem, {})
        media_entries.append({
            "type": "photo",
            "path": rel,
            "template": card.get("template", template),
            "width": card.get("width"),
            "height": card.get("height"),
        })
    if not media_entries:
        result["error"] = result["error"] or "renderer produced no files"
        return result
    result.update({"ok": True, "files": rel_files, "media": media_entries, "error": ""})
    return result


def render_templates_for_post(cfg: Config, post: Post, *, angle_hint: str = "") -> dict[str, Any]:
    """Tiny helper for previews/tests: the template that would be used."""
    template = choose_template(cfg, post, angle_hint)
    brand = load_brand(cfg)
    return {"template": template, "size": brand["templates"].get(template, {}).get("size", list(DEFAULT_SIZES["quote_card"]))}


def prune_generated_media(cfg: Config, queue: Any, *, now: datetime | None = None) -> int:
    """Delete old generated files not referenced by any queued post."""
    now = ensure_aware(now or utcnow())
    keep_days = max(1, cfg.get_int("media.keep_days", 14))
    cutoff = now - timedelta(days=keep_days)
    root = Path(cfg.get("media.output_dir") or "media/generated")
    if not root.is_absolute():
        root = cfg.root / root
    if not root.exists():
        return 0
    referenced: set[Path] = set()
    for post in getattr(queue, "posts", []) or []:
        media_items = list(post.media or [])
        for variant in post.variants.values():
            if variant.media:
                media_items.extend(variant.media)
        for item in media_items:
            if isinstance(item, dict) and item.get("path"):
                path = Path(str(item["path"]))
                if not path.is_absolute():
                    path = cfg.root / path
                referenced.add(path.resolve())
    removed = 0
    for path in sorted(root.rglob("*"), reverse=True):
        if path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass
            continue
        if path.resolve() in referenced:
            continue
        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=now.tzinfo)
        except OSError:
            continue
        if mtime < cutoff:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def list_templates(cfg: Config) -> list[dict[str, Any]]:
    brand = load_brand(cfg)
    return [
        {"id": template_id, "size": brand["templates"].get(template_id, {}).get("size", list(DEFAULT_SIZES.get(template_id, (1080, 1080))))}
        for template_id in SUPPORTED_TEMPLATES
    ]
