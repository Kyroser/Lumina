"""Quality control for generated posts (deterministic, testable, offline).

The QC pass grades a draft 0–10 across five transparent sub-scores:

  structure (2.5)       valid blocks, readable body/title, hashtag limits
  clarity_style (2.0)   banned / hype / clickbait phrases and punctuation
  originality (2.0)     similarity against recent published + queued posts
  safety_claims (2.0)   price/access claims checked against data/tools.json
                        + source excerpt grounding (numbers/dates/names/quotes)
  diversity (1.5)       angle/entity cooldowns and adjacent-type rules

A high-severity issue always blocks acceptance even if the numeric score is
high (e.g. a post similar to a recent one, an unhedged unverified claim).
Anything below ``content.qc.rewrite_below`` (or with a high-severity issue)
is sent back for a rewrite up to ``content.qc.max_rewrites`` times.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

from bot.config import Config
from bot.models import Post
from bot.queue import QueueStore
from bot.state import StateStore
from bot.tools_kb import ToolsKB
from bot.utils import ensure_aware, is_http_url, load_json, normalize_ws, to_iso, truncate, utcnow

log = logging.getLogger(__name__)

# High-severity issues that block publishing even when the score is high.
HARD_FAIL_CODES = {
    "empty_post",
    "too_similar",
    "duplicate_title",
    "unverified_claim",
    "unverified_access_claim",
    "banned_phrase_high",
    "unsupported_number",
    "unsupported_date",
    "unsupported_entity",
    "unsupported_quote",
    "quote_too_long",
}

CLAIM_KEYWORDS = (
    "قیمت", "رایگان", "پلن", "اشتراک", "هزینه", "پرداخت", "تخفیف", "نامحدود",
    "دسترسی", "در دسترس", "فیلترشکن", "فیلتر شکن", "ویپیان", "وی پی ان", "تحریم",
    "مسدود", "بدون محدودیت", "محدودیت روزانه",
    "price", "pricing", "free", "paid", "plan", "subscription", "cost", "discount",
    "unlimited", "access", "available", "availability", "blocked", "vpn", "sanction",
    "iran", "daily limit", "quota",
)
ACCESS_KEYWORDS = (
    "دسترسی", "در دسترس", "فیلترشکن", "فیلتر شکن", "ویپیان", "وی پی ان", "تحریم",
    "مسدود", "ایران", "access", "available", "availability", "blocked", "vpn",
    "sanction", "iran",
)
PRICE_KEYWORDS = (
    "قیمت", "رایگان", "پلن", "اشتراک", "هزینه", "پرداخت", "تخفیف", "نامحدود",
    "محدودیت روزانه", "price", "pricing", "free", "paid", "plan", "subscription",
    "cost", "discount", "unlimited", "daily limit", "quota",
)
HEDGE_PATTERNS = (
    "ممکن است", "ممکنه", "شاید", "تغییر کند", "تغییر کرده", "تغییر می‌کند", "تغییر میکند",
    "بررسی کن", "بررسی شود", "بررسی کنید", "چک کن", "چک کنید", "تأیید نشده", "تایید نشده",
    "تأیید نشده‌است", "تایید نشده است", "طبق اطلاعات فعلی", "در حال تغییر", "به‌روزرسانی",
    "رسمی را ببین", "صفحهٔ رسمی", "صفحه رسمی", "ممکن است متفاوت", "ممکن است تغییر",
    "may change", "might change", "can change", "could change", "possibly", "may be",
    "might be", "check", "verify", "not verified", "unverified", "according to",
    "official page", "varies", "may vary", "might vary", "subject to change",
)
ABSOLUTE_CLAIM_PATTERNS = (
    "کاملاً رایگان", "کاملا رایگان", "بدون فیلترشکن", "بدون فیلتر شکن", "بدون ویپیان",
    "بدون وی پی ان", "رایگان و نامحدود", "همیشه رایگان", "همیشه در دسترس",
    "always free", "fully free", "completely free", "free forever", "always available",
    "available in iran without", "no vpn needed", "unlimited free",
)
STOPWORDS = {
    "و", "در", "به", "از", "که", "این", "آن", "با", "برای", "را", "تا", "هم", "یا", "یک",
    "می", "نمی", "بر", "اگر", "اما", "بلکه", "چه", "چون", "پس", "هر", "نه", "بله", "است",
    "هست", "بود", "شد", "شود", "شده", "خود", "همه", "بدون", "طور", "مثل", "های", "ها",
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "are", "it", "this",
    "that", "with", "as", "be", "by", "at", "from", "your", "you", "we", "can", "will",
}
TRANS_TABLE = str.maketrans({
    "ي": "ی", "ك": "ک", "ۀ": "ه", "ة": "ه", "أ": "ا", "إ": "ا", "ٱ": "ا",
    "\u200c": " ", "\u200d": " ", "\u0640": " ",
})
DIACRITICS_RE = re.compile(r"[\u064B-\u0652\u0670]")
TOKEN_RE = re.compile(r"[A-Za-z0-9\u0600-\u06FF]+")
SENTENCE_RE = re.compile(r"[^.!?؟…\n]+[.!?؟…]?")
URL_RE_QC = re.compile(r"https?://\S+")
NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?")
DATE_TOKEN_RE = re.compile(
    r"\b(?:1[34]\d{2}|20\d{2})(?:[/\-]\d{1,2}(?:[/\-]\d{1,4})?)?\b"
)
QUOTE_SPAN_RE = re.compile(r"«([^»]{2,})»|“([^”]{2,})”|\"([^\"]{2,})\"")
MONTH_NAMES = (
    "ژانویه", "فوریه", "مارس", "آوریل", "مه", "ژوئن", "ژوئیه", "اوت", "سپتامبر", "اکتبر", "نوامبر", "دسامبر",
    "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور", "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند",
    "january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december",
)
MONTH_RE = re.compile(
    r"(?<![A-Za-z\u0600-\u06FF])(?:"
    + "|".join(re.escape(month) for month in sorted(MONTH_NAMES, key=len, reverse=True))
    + r")(?![A-Za-z\u0600-\u06FF])",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Text normalisation
# ---------------------------------------------------------------------------
def normalize_fa(text: Any) -> str:
    value = str(text or "").translate(TRANS_TABLE)
    value = DIACRITICS_RE.sub("", value)
    # Persian/Arabic digits -> ASCII so rules like 100% vs ۱۰۰٪ line up better.
    value = value.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    value = value.replace("٪", "%")
    return normalize_ws(value)


def normalize_for_match(text: Any) -> str:
    return normalize_fa(text).lower()


def tokenize(text: Any) -> list[str]:
    raw = [token.lower() for token in TOKEN_RE.findall(normalize_fa(text))]
    filtered = [token for token in raw if token not in STOPWORDS]
    return filtered or raw


def body_plain_text(post: Post) -> str:
    parts: list[str] = []
    for block in post.body_blocks or []:
        if not isinstance(block, dict):
            continue
        kind = str(block.get("kind") or "paragraph")
        if kind in ("paragraph", "heading", "code", "quote"):
            parts.append(str(block.get("text") or ""))
        elif kind == "list":
            parts.extend(str(item) for item in (block.get("items") or []))
        elif kind == "poll":
            parts.append(str(block.get("question") or ""))
            parts.extend(str(option) for option in (block.get("options") or []))
    return "\n".join(part for part in parts if part.strip())


def full_text_for_similarity(post: Post) -> str:
    parts = [post.title or "", body_plain_text(post)]
    return "\n".join(part for part in parts if part.strip())


# ---------------------------------------------------------------------------
# Banned phrases
# ---------------------------------------------------------------------------
def load_banned_rules(cfg: Config) -> list[dict[str, Any]]:
    path = Path(cfg.path("banned_phrases"))
    if not path.exists():
        return []
    try:
        raw = load_json(path, {})
    except (ValueError, OSError) as exc:
        log.warning("Could not read banned phrases %s: %s", path, exc)
        return []
    rules = raw.get("rules") if isinstance(raw, dict) else raw
    if not isinstance(rules, list):
        return []
    result: list[dict[str, Any]] = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        if not (rule.get("phrase") or rule.get("pattern")):
            continue
        item = dict(rule)
        item["severity"] = str(item.get("severity") or "medium").lower()
        if item["severity"] not in ("high", "medium", "low"):
            item["severity"] = "medium"
        result.append(item)
    return result


def find_banned(text: str, rules: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return matched banned rules with counts, avoiding nested double hits."""
    raw_text = str(text or "")
    normalized = normalize_for_match(raw_text)
    masked = [False] * len(normalized)
    hits: list[dict[str, Any]] = []

    phrase_rules = [rule for rule in rules if rule.get("phrase")]
    phrase_rules.sort(key=lambda rule: len(str(rule.get("phrase"))), reverse=True)
    for rule in phrase_rules:
        needle = normalize_for_match(rule.get("phrase"))
        if not needle:
            continue
        count = 0
        start = 0
        while True:
            index = normalized.find(needle, start)
            if index < 0:
                break
            end = index + len(needle)
            if not any(masked[index:end]):
                for pos in range(index, end):
                    masked[pos] = True
                count += 1
            start = index + max(1, len(needle))
        if count:
            hits.append({
                "rule": str(rule.get("phrase")), "kind": "phrase", "category": str(rule.get("category") or "other"),
                "severity": rule["severity"], "count": count, "note": str(rule.get("note") or ""),
            })

    for rule in rules:
        pattern = rule.get("pattern")
        if not pattern:
            continue
        try:
            matches = re.findall(str(pattern), raw_text, flags=re.IGNORECASE | re.MULTILINE)
        except re.error as exc:
            log.warning("Invalid banned pattern %r: %s", pattern, exc)
            continue
        if matches:
            # Ignore captcha-like huge capture lists; count non-empty match groups/lists.
            count = len(matches)
            if count:
                hits.append({
                    "rule": str(pattern), "kind": "pattern", "category": str(rule.get("category") or "other"),
                    "severity": rule["severity"], "count": count, "note": str(rule.get("note") or ""),
                })
    return hits


# ---------------------------------------------------------------------------
# Similarity
# ---------------------------------------------------------------------------
def shingles(text: str, size: int | None = None) -> set[tuple[str, ...]]:
    tokens = tokenize(text)
    if not tokens:
        return set()
    k = int(size) if size else (2 if len(tokens) < 25 else 3)
    if len(tokens) < k:
        return {tuple(tokens)}
    return {tuple(tokens[index : index + k]) for index in range(len(tokens) - k + 1)}


def jaccard_similarity(left: str, right: str) -> float:
    a, b = shingles(left), shingles(right)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def similarity_corpus(state: StateStore, queue: QueueStore | None, *, compare_last: int = 30, exclude_id: str = "") -> list[dict[str, Any]]:
    corpus: list[dict[str, Any]] = []
    history = state.data.get("published_history") or []
    for entry in history if isinstance(history, list) else []:
        if not isinstance(entry, dict):
            continue
        if entry.get("id") == exclude_id:
            continue
        text = str(entry.get("text") or entry.get("title") or "")
        if text.strip():
            corpus.append({"id": str(entry.get("id") or ""), "title": str(entry.get("title") or ""), "text": text, "origin": "history"})
    corpus = corpus[-max(1, compare_last):]
    if queue is not None:
        live_posts = [post for post in queue.posts if post.is_live and post.id != exclude_id]
        for post in live_posts:
            corpus.append({"id": post.id, "title": post.title, "text": full_text_for_similarity(post), "origin": "queue"})
    # Keep the most recent compare_last entries overall, history first unless queue adds more.
    return corpus[-max(1, compare_last):]


def compare_similarity(text: str, title: str, corpus: Iterable[dict[str, Any]], extra_texts: Iterable[str] | None = None) -> dict[str, Any]:
    best = {"similarity": 0.0, "id": "", "title": "", "origin": ""}
    duplicate_title = ""
    normalized_title = normalize_for_match(title)
    for entry in corpus:
        other_text = str(entry.get("text") or "")
        other_title = str(entry.get("title") or "")
        score = jaccard_similarity(text, other_text)
        if score > best["similarity"]:
            best = {"similarity": score, "id": str(entry.get("id") or ""), "title": other_title, "origin": str(entry.get("origin") or "")}
        if normalized_title and len(normalized_title) >= 12 and normalized_title == normalize_for_match(other_title):
            duplicate_title = str(entry.get("id") or other_title)
    for index, other in enumerate(extra_texts or []):
        score = jaccard_similarity(text, str(other or ""))
        if score > best["similarity"]:
            best = {"similarity": score, "id": f"run:{index}", "title": "", "origin": "same_run"}
    return {"max": round(float(best["similarity"]), 4), "closest": best, "duplicate_title": duplicate_title}


# ---------------------------------------------------------------------------
# Claims / tools safety
# ---------------------------------------------------------------------------
def _sentences(text: str) -> list[str]:
    return [normalize_ws(match.group(0)) for match in SENTENCE_RE.finditer(text or "") if match.group(0).strip()]


def _mentions_any(text: str, keywords: Iterable[str]) -> bool:
    lowered = normalize_for_match(text)
    return any(normalize_for_match(keyword) in lowered for keyword in keywords)


def _is_hedged(sentence: str) -> bool:
    lowered = normalize_for_match(sentence)
    return any(normalize_for_match(pattern) in lowered for pattern in HEDGE_PATTERNS)


def _mentioned_tools(text: str, entities: Iterable[str], kb: ToolsKB | None) -> list[dict[str, Any]]:
    if kb is None:
        return []
    lowered = normalize_for_match(text)
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entity in entities or []:
        tool = kb.find(str(entity))
        if tool and str(tool.get("id")) not in seen:
            found.append(tool)
            seen.add(str(tool.get("id")))
    for tool in kb.tools:
        tool_id = str(tool.get("id") or "")
        if tool_id in seen:
            continue
        names = [tool.get("name"), tool.get("name_fa"), tool_id]
        if any(name and normalize_for_match(name) in lowered for name in names):
            found.append(tool)
            seen.add(tool_id)
    return found


def evaluate_claims(post: Post, cfg: Config, kb: ToolsKB | None, *, now: datetime) -> tuple[list[dict[str, Any]], bool, float]:
    """Check price/access assertions and facts against tools.json."""
    issues: list[dict[str, Any]] = []
    needs_verification = False
    penalty = 0.0
    text = "\n".join(part for part in (post.title, body_plain_text(post)) if part)
    tools_in_post = _mentioned_tools(text, post.entities or [], kb)
    tool_names = [str(tool.get("name") or tool.get("id")) for tool in tools_in_post]

    for sentence in _sentences(text):
        if not _mentions_any(sentence, CLAIM_KEYWORDS):
            continue
        hedged = _is_hedged(sentence)
        # Absolute claims are unsafe even without naming a specific tool.
        if _mentions_any(sentence, ABSOLUTE_CLAIM_PATTERNS):
            code = "hedged_absolute_claim" if hedged else "unverified_access_claim"
            severity = "low" if hedged else "high"
            issues.append({"code": code, "severity": severity, "message": truncate(sentence, 160)})
            needs_verification = True
            penalty += 0.15 if hedged else 1.6
            continue
        mentions_access = _mentions_any(sentence, ACCESS_KEYWORDS)
        mentions_price = _mentions_any(sentence, PRICE_KEYWORDS)
        if not (mentions_access or mentions_price):
            continue
        sentence_tools = _mentioned_tools(sentence, [], kb)
        if not sentence_tools and any(phrase in normalize_for_match(sentence) for phrase in (
            "این ابزار", "این سرویس", "این پلتفرم", "همین ابزار", "this tool", "this service", "this platform",
        )):
            sentence_tools = tools_in_post
        # Sentences that do not name a tool (general advice like "قیمت را چک کن")
        # are not factual claims about a specific product; only absolute claims
        # (handled above) are flagged without a tool.
        if not sentence_tools:
            continue
        for tool in sentence_tools:
            name = str(tool.get("name") or tool.get("id"))
            fresh = bool(kb and kb.is_fresh(tool, now))
            access_ok = bool(kb and kb.is_access_verified(tool, now))
            if mentions_access and not access_ok:
                code = "hedged_unverified_claim" if hedged else "unverified_claim"
                issues.append({
                    "code": code, "severity": "low" if hedged else "high",
                    "message": f"{name}: {truncate(sentence, 120)}", "tool": str(tool.get("id") or ""),
                })
                needs_verification = True
                penalty += 0.15 if hedged else 1.4
            elif mentions_price and not fresh:
                code = "hedged_unverified_claim" if hedged else "unverified_claim"
                issues.append({
                    "code": code, "severity": "low" if hedged else "high",
                    "message": f"{name}: {truncate(sentence, 120)}", "tool": str(tool.get("id") or ""),
                })
                needs_verification = True
                penalty += 0.15 if hedged else 1.4

    # Facts: contract validation + source availability.
    facts = post.facts if isinstance(post.facts, list) else []
    if not isinstance(post.facts, list):
        issues.append({"code": "invalid_facts", "severity": "medium", "message": "facts must be a list"})
        penalty += 0.4
    for index, fact in enumerate(facts):
        if not isinstance(fact, dict) or not str(fact.get("claim") or "").strip() or not str(fact.get("source") or "").strip():
            issues.append({"code": "invalid_fact", "severity": "medium", "message": f"fact #{index + 1} needs claim and source"})
            penalty += 0.3
            continue
        claim = str(fact.get("claim") or "")
        source = str(fact.get("source") or "").strip()
        lowered_source = source.lower()
        if lowered_source == "source":
            if not is_http_url(str((post.source or {}).get("url") or "")):
                issues.append({"code": "missing_source_link", "severity": "medium", "message": f"fact #{index + 1} cites 'source' but post has no source URL"})
                penalty += 0.35
        elif lowered_source == "tools":
            if not any(kb and kb.is_fresh(tool, now) for tool in tools_in_post):
                issues.append({"code": "unverified_tool_fact", "severity": "medium", "message": f"fact #{index + 1} cites tools.json but no mentioned tool is fresh/verified"})
                needs_verification = True
                penalty += 0.45
        elif lowered_source == "internal":
            if _mentions_any(claim, CLAIM_KEYWORDS) and not _is_hedged(claim) and not claim.endswith(("بررسی شود", "check")):
                # Internal notes may describe the post, not assert tool prices/access.
                if any(word in normalize_for_match(claim) for word in ("قیمت", "رایگان", "دسترسی", "price", "free", "access")):
                    issues.append({"code": "unverified_claim", "severity": "high", "message": f"fact #{index + 1}: {truncate(claim, 120)}"})
                    needs_verification = True
                    penalty += 1.2
        elif not is_http_url(source):
            issues.append({"code": "invalid_fact_source", "severity": "medium", "message": f"fact #{index + 1} has unknown source {truncate(source, 60)!r}"})
            penalty += 0.25

    # Any mentioned tool that is not verified at all should be flagged for admin review,
    # even without a price/access sentence (so /verify can be done when convenient).
    if any(kb is not None and not kb.is_fresh(tool, now) for tool in tools_in_post):
        needs_verification = True

    return issues, needs_verification, min(penalty, 2.0)


# ---------------------------------------------------------------------------
# Source grounding (numbers / dates / names / quotes vs source excerpt)
# ---------------------------------------------------------------------------
def _ground_norm(value: Any) -> str:
    text = normalize_fa(value).lower()
    text = text.replace("\u200c", " ")
    return normalize_ws(text)


def _ground_numbers(text: str) -> list[str]:
    clean = URL_RE_QC.sub(" ", normalize_fa(text))
    return [match.group(0).replace(",", ".") for match in NUMBER_RE.finditer(clean)]


def _ground_supported_number(number: str, excerpt_norm: str, excerpt_numbers: set[str]) -> bool:
    token = number.replace(",", ".")
    if token in excerpt_numbers:
        return True
    if token.endswith(".0") and token[:-2] in excerpt_numbers:
        return True
    try:
        pattern = r"(?<![\d.,])" + re.escape(token) + r"(?![\d.,])"
        return bool(re.search(pattern, excerpt_norm))
    except re.error:
        return False


def _quote_word_count(text: str) -> int:
    return len([word for word in re.split(r"\s+", str(text or "").strip()) if word])


def _quote_supported(quote: str, excerpt_norm: str) -> bool:
    needle = _ground_norm(quote).strip(" .،,;؛:!?؟\"'«»“”")
    if not needle:
        return True
    return needle in excerpt_norm


def evaluate_grounding(post: Post, cfg: Config) -> tuple[list[dict[str, Any]], float]:
    """Check factual text against the stored source excerpt.

    * numbers and years/dates must appear in the excerpt,
    * declared entity names must appear in the excerpt,
    * quoted spans longer than 15 words are flagged, and direct quotes
      (3+ words, or quote blocks with attribution) must be in the excerpt.

    Runs only when the post carries a source excerpt; evergreen posts are
    unaffected.
    """
    if not cfg.get_bool("content.qc.grounding", True):
        return [], 0.0
    source = post.source if isinstance(post.source, dict) else {}
    excerpt = str(
        source.get("excerpt") or source.get("summary") or source.get("content") or source.get("text") or ""
    ).strip()
    if not excerpt:
        return [], 0.0
    source_title = str(source.get("title") or "").strip()
    excerpt_all = (source_title + "\n" + excerpt).strip()
    excerpt_norm = _ground_norm(excerpt_all)
    excerpt_numbers = set(_ground_numbers(excerpt_all))

    issues: list[dict[str, Any]] = []
    penalty = 0.0
    text = "\n".join(part for part in (post.title, body_plain_text(post)) if part)

    # Dates (years / numeric dates / month names).
    date_tokens: list[str] = []
    for match in DATE_TOKEN_RE.finditer(normalize_fa(text)):
        token = match.group(0)
        if token not in date_tokens:
            date_tokens.append(token)
    date_penalty_count = 0
    for token in date_tokens:
        if _ground_supported_number(token, excerpt_norm, excerpt_numbers):
            continue
        if date_penalty_count < 2:
            issues.append({
                "code": "unsupported_date", "severity": "high",
                "message": f"date {token!r} is not supported by the source excerpt",
            })
            penalty += 0.45
            date_penalty_count += 1
    month_penalty_count = 0
    for match in MONTH_RE.finditer(normalize_fa(text)):
        token = _ground_norm(match.group(0))
        if token in excerpt_norm:
            continue
        if month_penalty_count < 1:
            issues.append({
                "code": "unsupported_date", "severity": "high",
                "message": f"month {token!r} is not supported by the source excerpt",
            })
            penalty += 0.35
            month_penalty_count += 1

    # Numbers not already covered by a date token.
    numbers: list[str] = []
    for raw_number in _ground_numbers(text):
        number = raw_number.replace(",", ".")
        if any(number in date_token or date_token in number for date_token in date_tokens):
            continue
        if number not in numbers:
            numbers.append(number)
    number_penalty_count = 0
    for number in numbers:
        if _ground_supported_number(number, excerpt_norm, excerpt_numbers):
            continue
        if number_penalty_count < 3:
            issues.append({
                "code": "unsupported_number", "severity": "high",
                "message": f"number {number!r} is not supported by the source excerpt",
            })
            penalty += 0.5
            number_penalty_count += 1

    # Declared entity names.
    entity_penalty_count = 0
    for entity in post.entities or []:
        name = _ground_norm(entity)
        if len(name) < 2:
            continue
        if name in excerpt_norm or (excerpt_norm and excerpt_norm in name):
            continue
        if entity_penalty_count < 3:
            issues.append({
                "code": "unsupported_entity", "severity": "high",
                "message": f"name {truncate(str(entity), 60)!r} is not supported by the source excerpt",
            })
            penalty += 0.4
            entity_penalty_count += 1

    # Quotes (inline quoted spans + attributed quote blocks).
    quote_candidates: list[str] = []
    for match in QUOTE_SPAN_RE.finditer(text):
        quote = next((group for group in match.groups() if group), "")
        if quote.strip():
            quote_candidates.append(quote.strip())
    for block in post.body_blocks or []:
        if not isinstance(block, dict) or str(block.get("kind") or "") != "quote":
            continue
        quote = str(block.get("text") or "").strip()
        attribution = str(block.get("attribution") or "").strip()
        if quote and attribution:
            quote_candidates.append(quote)
    seen_quotes: set[str] = set()
    quote_penalty_count = 0
    long_quote_flagged = False
    for quote in quote_candidates:
        key = _ground_norm(quote)
        if key in seen_quotes:
            continue
        seen_quotes.add(key)
        words = _quote_word_count(quote)
        if words > 15 and not long_quote_flagged:
            issues.append({
                "code": "quote_too_long", "severity": "high",
                "message": f"quote has {words} words (max 15): {truncate(quote, 100)}",
            })
            penalty += 0.4
            long_quote_flagged = True
        if words >= 3 and not _quote_supported(quote, excerpt_norm) and quote_penalty_count < 2:
            issues.append({
                "code": "unsupported_quote", "severity": "high",
                "message": f"quote is not supported by the source excerpt: {truncate(quote, 100)}",
            })
            penalty += 0.5
            quote_penalty_count += 1

    return issues, min(2.0, penalty)


# ---------------------------------------------------------------------------
# Diversity audit
# ---------------------------------------------------------------------------
def evaluate_diversity(
    post: Post,
    cfg: Config,
    state: StateStore,
    queue: QueueStore | None,
    *,
    today: date,
) -> tuple[list[dict[str, Any]], float]:
    issues: list[dict[str, Any]] = []
    penalty = 0.0
    angle_days = max(1, cfg.get_int("content.diversity.angle_cooldown_days", 30))
    entity_days = max(1, cfg.get_int("content.diversity.entity_cooldown_days", 5))
    if post.angle and state.angle_used_within(post.angle, angle_days, today):
        issues.append({"code": "angle_cooldown", "severity": "medium", "message": f"angle {post.angle} was used within {angle_days} days"})
        penalty += 0.7
    seen_entities: set[str] = set()
    for entity in post.entities or []:
        key = normalize_for_match(entity)
        if not key or key in seen_entities:
            continue
        seen_entities.add(key)
        if state.entity_used_within(entity, entity_days, today):
            issues.append({"code": "entity_cooldown", "severity": "medium", "message": f"entity {entity} was used within {entity_days} days"})
            penalty += 0.45
    if queue is not None and (cfg.get_bool("content.diversity.adjacent_same_type", False) or cfg.get_bool("content.diversity.adjacent_same_entity", False)):
        others = [other for other in queue.posts if other.id != post.id]
        others.sort(key=lambda other: (other.earliest_live_at or other.created_at or "", other.id))
        latest = others[-1] if others else None
        if latest is not None:
            if cfg.get_bool("content.diversity.adjacent_same_type", False) and latest.type == post.type:
                issues.append({"code": "adjacent_type", "severity": "medium", "message": f"same type as previous post ({post.type})"})
                penalty += 0.4
            if cfg.get_bool("content.diversity.adjacent_same_entity", False):
                left = {normalize_for_match(entity) for entity in latest.entities or []}
                right = {normalize_for_match(entity) for entity in post.entities or []}
                if left & right:
                    issues.append({"code": "adjacent_entity", "severity": "medium", "message": "same entity as previous post"})
                    penalty += 0.4
    return issues, penalty


# ---------------------------------------------------------------------------
# Main evaluation
# ---------------------------------------------------------------------------
def _block_issue(block: Any, index: int) -> str:
    if not isinstance(block, dict):
        return f"block #{index + 1} is not an object"
    kind = str(block.get("kind") or "")
    if kind not in ("paragraph", "heading", "list", "code", "quote", "poll"):
        return f"block #{index + 1} has unknown kind {kind!r}"
    if kind == "list":
        items = [str(item).strip() for item in (block.get("items") or []) if str(item).strip()]
        if len(items) < 2:
            return f"block #{index + 1} list needs at least 2 items"
    elif kind == "poll":
        options = [str(option).strip() for option in (block.get("options") or []) if str(option).strip()]
        if not str(block.get("question") or "").strip() or len(options) < 2:
            return f"block #{index + 1} poll needs question and at least 2 options"
    elif not str(block.get("text") or "").strip():
        return f"block #{index + 1} ({kind}) has no text"
    return ""


def evaluate_post(
    post: Post,
    cfg: Config,
    state: StateStore,
    *,
    queue: QueueStore | None = None,
    kb: ToolsKB | None = None,
    banned_rules: list[dict[str, Any]] | None = None,
    extra_texts: Iterable[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Grade a draft. Pure: does not mutate state/queue/post."""
    now = ensure_aware(now or utcnow())
    day = cfg.local_day(now)
    today = date.fromisoformat(day)
    rules = banned_rules if banned_rules is not None else load_banned_rules(cfg)
    kb = kb if kb is not None else ToolsKB.load(cfg.path("tools"))
    issues: list[dict[str, Any]] = []
    text = body_plain_text(post)
    full_text = full_text_for_similarity(post)
    title = str(post.title or "").strip()
    language = post.language if post.language in ("fa", "en") else "fa"

    # --- structure -------------------------------------------------------
    structure = 2.5
    if not title:
        issues.append({"code": "empty_post", "severity": "high", "message": "post has no title"})
        structure = 0.0
    else:
        if not 12 <= len(title) <= 115:
            issues.append({"code": "title_length", "severity": "low", "message": f"title length is {len(title)} chars"})
            structure -= 0.35
    blocks = [block for block in (post.body_blocks or []) if isinstance(block, dict)]
    if not blocks or not text.strip():
        issues.append({"code": "empty_post", "severity": "high", "message": "post body is empty"})
        structure = 0.0
    else:
        if len(blocks) < 2:
            issues.append({"code": "too_few_blocks", "severity": "medium", "message": "expected at least 2 body blocks"})
            structure -= 0.7
        for index, block in enumerate(post.body_blocks or []):
            problem = _block_issue(block, index)
            if problem:
                issues.append({"code": "invalid_block", "severity": "medium", "message": problem})
                structure -= 0.45
        min_chars = 100 if language == "fa" else 90
        if len(text.strip()) < min_chars:
            issues.append({"code": "too_short", "severity": "medium", "message": f"body is only {len(text.strip())} chars"})
            structure -= 0.55
        if len(text.strip()) > 6500:
            issues.append({"code": "too_long", "severity": "low", "message": "body is longer than 6500 chars"})
            structure -= 0.2
    hashtags = [str(tag).strip() for tag in (post.hashtags or [])]
    max_tags = cfg.get_int("content.hashtags.max", 3)
    min_tags = cfg.get_int("content.hashtags.min", 0)
    if len(hashtags) > max_tags or len(hashtags) < min_tags:
        issues.append({"code": "hashtag_count", "severity": "medium", "message": f"{len(hashtags)} hashtags (allowed {min_tags}..{max_tags})"})
        structure -= 0.4
    bad_tags = [tag for tag in hashtags if not tag.startswith("#") or " " in tag or len(tag) < 2]
    if bad_tags:
        issues.append({"code": "invalid_hashtag", "severity": "low", "message": f"bad hashtags: {bad_tags[:3]}"})
        structure -= 0.2
    if len(set(tag.lower() for tag in hashtags)) != len(hashtags):
        issues.append({"code": "duplicate_hashtag", "severity": "low", "message": "duplicate hashtags"})
        structure -= 0.15
    structure = max(0.0, min(2.5, structure))

    # --- clarity / banned phrases ---------------------------------------
    clarity = 2.0
    hits = find_banned(full_text, rules)
    for hit in hits:
        severity = hit["severity"]
        code = f"banned_phrase_{severity}"
        issues.append({
            "code": code, "severity": severity,
            "message": f"{'pattern' if hit['kind'] == 'pattern' else 'phrase'} «{hit['rule']}» x{hit['count']} ({hit['category']})",
        })
        count = min(3, int(hit["count"]))
        clarity -= {"high": 1.1, "medium": 0.55, "low": 0.22}[severity] * count
    exclamations = str(title + " " + text).count("!") + str(title + " " + text).count("！")
    if exclamations > 1 and not any(hit["rule"] == "!{3,}" for hit in hits):
        issues.append({"code": "too_many_exclamations", "severity": "low", "message": "more than one exclamation mark"})
        clarity -= 0.25
    if len(title) >= 16 and any(ch.isalpha() for ch in title) and title == title.upper() and any("A" <= ch <= "Z" for ch in title):
        issues.append({"code": "all_caps_title", "severity": "medium", "message": "title is all caps"})
        clarity -= 0.5
    emoji_count = len(re.findall(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", full_text))
    if emoji_count > 4:
        issues.append({"code": "too_many_emoji", "severity": "low", "message": f"{emoji_count} emojis"})
        clarity -= 0.2
    clarity = max(0.0, min(2.0, clarity))

    # --- originality / similarity ---------------------------------------
    threshold = max(0.05, cfg.get_float("content.similarity.threshold", 0.62))
    compare_last = max(1, cfg.get_int("content.similarity.compare_last", 30))
    corpus = similarity_corpus(state, queue, compare_last=compare_last, exclude_id=post.id)
    similarity = compare_similarity(full_text, title, corpus, extra_texts=extra_texts)
    max_sim = float(similarity["max"])
    originality = 2.0
    if similarity["duplicate_title"]:
        issues.append({"code": "duplicate_title", "severity": "high", "message": f"same title as {similarity['duplicate_title']}"})
        originality = 0.0
    if max_sim >= threshold:
        issues.append({
            "code": "too_similar", "severity": "high",
            "message": f"similarity {max_sim:.2f} >= threshold {threshold:.2f} ({similarity['closest'].get('id')})",
        })
        originality = 0.0
    else:
        ramp_start = threshold * 0.4
        if max_sim > ramp_start:
            originality = 2.0 * max(0.0, 1.0 - (max_sim - ramp_start) / max(0.01, threshold - ramp_start))
    originality = max(0.0, min(2.0, originality))

    # --- safety / claims -------------------------------------------------
    claim_issues, needs_verification, claim_penalty = evaluate_claims(post, cfg, kb, now=now)
    issues.extend(claim_issues)
    grounding_issues, grounding_penalty = evaluate_grounding(post, cfg)
    issues.extend(grounding_issues)
    safety = max(0.0, 2.0 - claim_penalty - grounding_penalty)

    # --- diversity -------------------------------------------------------
    diversity_issues, diversity_penalty = evaluate_diversity(post, cfg, state, queue, today=today)
    issues.extend(diversity_issues)
    diversity = max(0.0, 1.5 - diversity_penalty)

    subscores = {
        "structure": round(structure, 2),
        "clarity_style": round(clarity, 2),
        "originality": round(originality, 2),
        "safety_claims": round(safety, 2),
        "diversity": round(diversity, 2),
    }
    score = round(max(0.0, min(10.0, sum(subscores.values()))), 2)
    hard_fail = any(str(issue.get("code")) in HARD_FAIL_CODES for issue in issues)
    min_score = cfg.get_float("content.qc.min_score", 6.5)
    passed = (not hard_fail) and score >= min_score
    severity_rank = {"low": 0, "medium": 1, "high": 2}
    issues.sort(key=lambda issue: -severity_rank.get(str(issue.get("severity")), 0))
    return {
        "score": score,
        "subscores": subscores,
        "issues": issues,
        "needs_verification": bool(needs_verification),
        "banned": hits,
        "similarity": similarity,
        "threshold": threshold,
        "hard_fail": bool(hard_fail),
        "passed": bool(passed),
        "word_count": len(tokenize(full_text)),
        "char_count": len(text),
        "checked_at": to_iso(now),
    }


def needs_rewrite(report: dict[str, Any], cfg: Config) -> bool:
    rewrite_below = cfg.get_float("content.qc.rewrite_below", 7.0)
    return bool(report.get("hard_fail")) or float(report.get("score", 0.0)) < rewrite_below


def accept_report(report: dict[str, Any], cfg: Config) -> bool:
    min_score = cfg.get_float("content.qc.min_score", 6.5)
    return (not report.get("hard_fail", True)) and float(report.get("score", 0.0)) >= min_score


def apply_report(post: Post, report: dict[str, Any], *, rewritten: int = 0) -> dict[str, Any]:
    quality = dict(report)
    quality["rewritten"] = int(rewritten)
    post.quality = quality
    if quality.get("needs_verification") and not post.editorial_note:
        post.editorial_note = "نیاز به بررسی قیمت/دسترسی ابزار با /verify"
    return quality


def issue_summary(report: dict[str, Any], limit: int = 8) -> str:
    lines: list[str] = []
    for issue in (report.get("issues") or [])[:limit]:
        lines.append(f"- [{issue.get('severity')}] {issue.get('code')}: {issue.get('message')}")
    return "\n".join(lines) or "- no issues reported"


# ---------------------------------------------------------------------------
# CTA selection (data/cta.yaml)
# ---------------------------------------------------------------------------
def load_cta_config(cfg: Config) -> dict[str, Any]:
    path = Path(cfg.path("cta"))
    if not path.exists():
        return {"enabled": False, "max_per_10_posts": 0, "entries": []}
    try:
        import yaml

        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - malformed CTA file disables CTA
        log.warning("Could not read CTA file %s: %s", path, exc)
        return {"enabled": False, "max_per_10_posts": 0, "entries": []}
    if not isinstance(raw, dict):
        return {"enabled": False, "max_per_10_posts": 0, "entries": []}
    entries = [entry for entry in (raw.get("entries") or []) if isinstance(entry, dict)]
    try:
        cap = max(0, int(raw.get("max_per_10_posts", 1) or 0))
    except (TypeError, ValueError):
        cap = 0
    return {"enabled": bool(raw.get("enabled", False)), "max_per_10_posts": cap, "entries": entries}


def eligible_cta_entries(cfg: Config, language: str) -> list[dict[str, Any]]:
    cta_cfg = load_cta_config(cfg)
    lang = "fa" if language == "fa" else "en"
    result: list[dict[str, Any]] = []
    for entry in cta_cfg["entries"]:
        url = str(entry.get("url") or "").strip()
        if not is_http_url(url) or "REPLACE_ME" in url.upper():
            continue
        if not str(entry.get(f"text_{lang}") or entry.get("text") or "").strip():
            continue
        result.append(dict(entry))
    return result


def select_cta(cfg: Config, state: StateStore, queue: QueueStore | None, language: str) -> dict[str, Any] | None:
    """Pick a soft CTA obeying enabled, REPLACE_ME and max_per_10_posts."""
    cta_cfg = load_cta_config(cfg)
    if not cta_cfg["enabled"] or cta_cfg["max_per_10_posts"] <= 0:
        return None
    eligible = eligible_cta_entries(cfg, language)
    if not eligible:
        return None
    recent_posts: list[Any] = []
    if queue is not None:
        recent_posts = sorted(queue.posts, key=lambda post: (post.created_at or "", post.id), reverse=True)[:10]
    with_cta = sum(1 for post in recent_posts if getattr(post, "cta", None))
    if with_cta >= cta_cfg["max_per_10_posts"]:
        return None
    rotation = len(queue.posts) if queue is not None else 0
    return dict(eligible[rotation % len(eligible)])
