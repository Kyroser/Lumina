"""Automated daily/weekly reports and growth tracking (Part 4).

Reports are plain JSON files in ``data/reports/`` (committed by the reports
workflow) built only from data that already lives in ``data/state.json`` and
optionally the queue snapshot:

  * daily counters (published, failed, skipped, assisted, planned),
  * editor log (generated, rejected, errors, needs_verification),
  * source health (worked, failed, blocked, items),
  * platform events + health + growth snapshots,
  * queue status counts (when a QueueStore is supplied).

No network calls and no secrets. Every write is atomic. ``dry_run`` builds the
same report in memory without touching state, report files or pruning.

File naming:
  daily  -> ``data/reports/<YYYY-MM-DD>.json``
  weekly -> ``data/reports/<period_end>-weekly.json`` (7 Tehran-local days)

Scheduled runs (``run_due_reports``) create the report for yesterday once
(``state.reports.last_daily_date``), and a weekly report on Saturday local
time covering the previous Saturday..Friday week.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from bot.config import Config
from bot.errors import ConfigError
from bot.platforms.assisted import load_packs
from bot.queue import QueueStore
from bot.state import StateStore
from bot.tools_kb import ToolsKB
from bot.utils import atomic_write_json, ensure_aware, is_http_url, load_json, parse_iso, to_iso, truncate, utcnow

log = logging.getLogger(__name__)

REPORT_SCHEMA_VERSION = 1
REPORT_KINDS = ("daily", "weekly")

METRIC_KEYS = ("published", "failed", "skipped", "assisted", "planned")

PLATFORM_FA = {
    "telegram": "تلگرام",
    "bale": "بله",
    "eitaa": "ایتا",
    "rubika": "روبیکا",
    "x": "ایکس",
    "instagram": "اینستاگرام",
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _fa_platform(name: str) -> str:
    return PLATFORM_FA.get(str(name or ""), str(name or ""))


def parse_day(value: Any) -> date:
    raw = str(value or "").strip()[:10]
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ConfigError(f"invalid report day {value!r}; expected YYYY-MM-DD") from exc


def _period_days(start: date, end: date) -> list[str]:
    days: list[str] = []
    cursor = start
    while cursor <= end:
        days.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return days


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def report_filename(report: dict[str, Any]) -> str:
    kind = str(report.get("kind") or "daily")
    if kind == "weekly":
        return f"{report.get('period_end') or report.get('date')}-weekly.json"
    return f"{report.get('period_start') or report.get('date')}.json"


def report_path(cfg: Config, report: dict[str, Any]) -> Path:
    return cfg.path("reports_dir") / report_filename(report)


def load_reports(cfg: Config, limit: int = 30) -> list[dict[str, Any]]:
    """Read stored report files newest-first (filename order)."""
    directory = cfg.path("reports_dir")
    if not directory.exists():
        return []
    reports: list[dict[str, Any]] = []
    try:
        paths = sorted(directory.glob("*.json"), reverse=True)
    except OSError:
        return []
    max_items = max(1, int(limit or 1))
    for path in paths[:max_items]:
        try:
            raw = load_json(path, None)
        except (ValueError, OSError):
            continue
        if isinstance(raw, dict):
            raw.setdefault("file", path.name)
            reports.append(raw)
    return reports


def latest_report(cfg: Config, kind: str | None = None) -> dict[str, Any] | None:
    for item in load_reports(cfg, limit=1000):
        item_kind = str(item.get("kind") or ("weekly" if str(item.get("file") or "").endswith("-weekly.json") else "daily"))
        if kind and item_kind != kind:
            continue
        return item
    return None


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------
def _daily_totals(state: StateStore, days: list[str]) -> tuple[dict[str, int], dict[str, dict[str, int]]]:
    totals = {key: 0 for key in METRIC_KEYS}
    platforms: dict[str, dict[str, int]] = {}
    for day in days:
        daily = state.daily_counts(day)
        for metric in METRIC_KEYS:
            bucket = daily.get(metric) or {}
            for platform, value in bucket.items():
                amount = _int(value)
                totals[metric] += amount
                row = platforms.setdefault(str(platform), {key: 0 for key in METRIC_KEYS})
                row[metric] += amount
        # Keep platforms that only appear in growth/events? merged by caller.
        for metric, bucket in daily.items():
            if metric in METRIC_KEYS:
                continue
            for platform, value in bucket.items():
                amount = _int(value)
                row = platforms.setdefault(str(platform), {key: 0 for key in METRIC_KEYS})
                row[str(metric)] = row.get(str(metric), 0) + amount
    return totals, platforms


def _editorial(state: StateStore, days: list[str]) -> dict[str, Any]:
    editor_log = state.data.get("editor_log") if isinstance(state.data.get("editor_log"), dict) else {}
    variety = state.data.get("variety_log") if isinstance(state.data.get("variety_log"), dict) else {}
    history = state.data.get("published_history") if isinstance(state.data.get("published_history"), list) else []
    day_set = set(days)
    generated = 0
    rejected = 0
    errors = 0
    needs_verification = 0
    languages: Counter[str] = Counter()
    issue_codes: Counter[str] = Counter()
    types: Counter[str] = Counter()
    angles: Counter[str] = Counter()
    entities: Counter[str] = Counter()
    per_day: dict[str, dict[str, int]] = {}
    for day in days:
        entry = editor_log.get(day)
        if not isinstance(entry, dict):
            continue
        gen_items = entry.get("generated") if isinstance(entry.get("generated"), list) else []
        rej_items = entry.get("rejected") if isinstance(entry.get("rejected"), list) else []
        err_items = entry.get("errors") if isinstance(entry.get("errors"), list) else []
        generated += len(gen_items)
        rejected += len(rej_items)
        errors += len(err_items)
        for item in gen_items:
            if isinstance(item, dict):
                if item.get("needs_verification"):
                    needs_verification += 1
                if item.get("language"):
                    languages[str(item.get("language"))] += 1
        for item in rej_items:
            if isinstance(item, dict):
                for code in item.get("issue_codes") or []:
                    issue_codes[str(code)] += 1
        per_day[day] = {"generated": len(gen_items), "rejected": len(rej_items), "errors": len(err_items)}
        vday = variety.get(day)
        if isinstance(vday, dict):
            for key, counter in (("types", types), ("angles", angles), ("entities", entities)):
                bucket = vday.get(key)
                if isinstance(bucket, dict):
                    for name, value in bucket.items():
                        counter[str(name)] += _int(value)
    published_posts = [item for item in history if isinstance(item, dict) and str(item.get("day") or "") in day_set]
    published_types: Counter[str] = Counter()
    published_languages: Counter[str] = Counter()
    for item in published_posts:
        if item.get("type"):
            published_types[str(item.get("type"))] += 1
        if item.get("language"):
            published_languages[str(item.get("language"))] += 1
    return {
        "generated": generated,
        "rejected": rejected,
        "errors": errors,
        "needs_verification": needs_verification,
        "languages": dict(languages),
        "types": dict(types),
        "angles": dict(angles),
        "entities": dict(entities),
        "issue_codes": dict(issue_codes),
        "days": per_day,
        "published_posts": len(published_posts),
        "published_types": dict(published_types),
        "published_languages": dict(published_languages),
    }


def _sources(state: StateStore, days: list[str]) -> dict[str, Any]:
    sources_daily = state.data.get("sources_daily") if isinstance(state.data.get("sources_daily"), dict) else {}
    totals = {"worked": 0, "failed": 0, "blocked": 0, "items": 0}
    per_source: dict[str, dict[str, int]] = {}
    for day in days:
        summary = sources_daily.get(day)
        if not isinstance(summary, dict):
            continue
        for key in totals:
            totals[key] += _int(summary.get(key))
        details = summary.get("details") if isinstance(summary.get("details"), list) else []
        for item in details:
            if not isinstance(item, dict):
                continue
            name = str(item.get("source") or "")
            if not name:
                continue
            row = per_source.setdefault(name, {"ok": 0, "failed": 0, "blocked": 0, "items": 0})
            status = str(item.get("status") or "failed")
            key = "ok" if status == "ok" else ("blocked" if status == "blocked" else "failed")
            row[key] += 1
            row["items"] += _int(item.get("items"))
    return {**totals, "sources": per_source}


def _growth_snapshot(state: StateStore, start: date, end: date) -> dict[str, Any]:
    growth = state.data.get("growth") if isinstance(state.data.get("growth"), dict) else {}
    by_platform: dict[str, list[tuple[str, int]]] = {}
    recorded_days: set[str] = set()
    for day, bucket in growth.items():
        if not isinstance(bucket, dict):
            continue
        try:
            stamp = date.fromisoformat(str(day)[:10])
        except ValueError:
            continue
        if stamp > end:
            continue
        if start <= stamp <= end:
            recorded_days.add(str(day)[:10])
        for platform, value in bucket.items():
            try:
                members = int(value)
            except (TypeError, ValueError):
                continue
            by_platform.setdefault(str(platform), []).append((stamp.isoformat(), members))
    summary: dict[str, dict[str, Any]] = {}
    for platform, rows in by_platform.items():
        rows.sort(key=lambda pair: pair[0])
        inside = [(day, value) for day, value in rows if start.isoformat() <= day <= end.isoformat()]
        before = [(day, value) for day, value in rows if day < start.isoformat()]
        if not inside:
            continue
        latest_day, latest = inside[-1]
        if before:
            baseline_day, baseline = before[-1]
        else:
            baseline_day, baseline = inside[0]
        summary[platform] = {
            "baseline": baseline,
            "baseline_day": baseline_day,
            "latest": latest,
            "latest_day": latest_day,
            "delta": latest - baseline,
            "recorded_days": len(inside),
        }
    return {"platforms": summary, "recorded_days": sorted(recorded_days)}


def _event_rows(cfg: Config, state: StateStore, days: list[str]) -> list[dict[str, Any]]:
    events = state.data.get("platform_events") if isinstance(state.data.get("platform_events"), list) else []
    day_set = set(days)
    rows: list[dict[str, Any]] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        stamp = parse_iso(event.get("at"))
        if stamp is None:
            continue
        # Convert stored UTC timestamps to the configured local calendar day.
        day_key = ensure_aware(stamp).astimezone(cfg.tz).date().isoformat()
        if day_key not in day_set:
            continue
        rows.append({
            "at": to_iso(stamp),
            "day": day_key,
            "platform": str(event.get("platform") or "unknown"),
            "kind": str(event.get("kind") or "event"),
            "message": truncate(str(event.get("message") or ""), 300),
        })
    rows.sort(key=lambda row: str(row.get("at") or ""))
    return rows


def _platform_events(
    cfg: Config,
    state: StateStore,
    days: list[str],
    platforms: dict[str, dict[str, Any]],
    *,
    rows: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    rows = rows if rows is not None else _event_rows(cfg, state, days)
    counts: Counter[str] = Counter()
    for event in rows:
        platform = str(event.get("platform") or "unknown")
        kind = str(event.get("kind") or "event")
        counts[f"{platform}:{kind}"] += 1
        row = platforms.setdefault(platform, {key: 0 for key in METRIC_KEYS})
        row.setdefault("events", {})
        row["events"][kind] = _int(row["events"].get(kind)) + 1
    return dict(counts)


def _published_links(
    cfg: Config,
    state: StateStore,
    queue: QueueStore | None,
    days: list[str],
) -> list[dict[str, Any]]:
    """Concrete published links / ids collected from the queue and history."""
    day_set = set(days)
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add(row: dict[str, Any]) -> None:
        key = (str(row.get("post_id") or ""), str(row.get("platform") or ""))
        if not key[0] or not key[1] or key in seen:
            return
        seen.add(key)
        rows.append(row)

    if queue is not None:
        for post in queue.posts:
            for platform, variant in post.variants.items():
                if variant.status != "published":
                    continue
                stamp = parse_iso(variant.published_at) or parse_iso(variant.scheduled_at)
                day_key = cfg.local_day(ensure_aware(stamp)) if stamp is not None else ""
                if day_key not in day_set:
                    continue
                meta = variant.meta if isinstance(variant.meta, dict) else {}
                url = str(variant.published_url or meta.get("url") or "")
                add({
                    "post_id": post.id,
                    "title": truncate(post.title or post.id, 120),
                    "language": post.language,
                    "platform": platform,
                    "day": day_key,
                    "url": url if is_http_url(url) else "",
                    "external_id": str(variant.external_id or ""),
                    "source_url": str((post.source or {}).get("url") or ""),
                })

    history = state.data.get("published_history") if isinstance(state.data.get("published_history"), list) else []
    for entry in history:
        if not isinstance(entry, dict):
            continue
        links = entry.get("links") if isinstance(entry.get("links"), dict) else {}
        external_ids = entry.get("external_ids") if isinstance(entry.get("external_ids"), dict) else {}
        by_day = entry.get("published_by_day") if isinstance(entry.get("published_by_day"), dict) else {}
        for platform in entry.get("platforms") or []:
            name = str(platform)
            day_key = str(by_day.get(name) or entry.get("day") or "")
            if day_key not in day_set:
                continue
            url = str(links.get(name) or "")
            add({
                "post_id": str(entry.get("id") or ""),
                "title": truncate(str(entry.get("title") or entry.get("id") or ""), 120),
                "language": str(entry.get("language") or ""),
                "platform": name,
                "day": day_key,
                "url": url if is_http_url(url) else "",
                "external_id": str(external_ids.get(name) or ""),
                "source_url": str(entry.get("source") or ""),
            })
    rows.sort(key=lambda row: (str(row.get("day") or ""), str(row.get("post_id") or ""), str(row.get("platform") or "")))
    return rows[:120]


def _llm_usage(cfg: Config, state: StateStore, days: list[str]) -> dict[str, Any]:
    quota = state.data.get("quota") if isinstance(state.data.get("quota"), dict) else {}
    used: Counter[str] = Counter()
    per_day: dict[str, dict[str, int]] = {}
    for day in days:
        bucket = quota.get(day)
        if not isinstance(bucket, dict):
            continue
        clean: dict[str, int] = {}
        for provider, value in bucket.items():
            amount = _int(value)
            used[str(provider)] += amount
            clean[str(provider)] = amount
        if clean:
            per_day[day] = clean
    limits: dict[str, int] = {}
    for raw in cfg.get_list("llm.providers", []):
        if isinstance(raw, dict) and raw.get("name"):
            limits[str(raw.get("name")).strip().lower()] = max(0, _int(raw.get("daily_limit")))
    event_rows = state.data.get("llm_events") if isinstance(state.data.get("llm_events"), list) else []
    day_set = set(days)
    kinds: Counter[str] = Counter()
    failures: list[dict[str, Any]] = []
    for event in event_rows:
        if not isinstance(event, dict):
            continue
        stamp = parse_iso(event.get("at"))
        if stamp is None:
            continue
        day_key = cfg.local_day(ensure_aware(stamp))
        if day_key not in day_set:
            continue
        kind = str(event.get("kind") or "event")
        kinds[kind] += 1
        if kind in ("request_failed", "quota_exhausted", "invalid_json"):
            failures.append({
                "at": to_iso(stamp), "provider": str(event.get("provider") or ""),
                "kind": kind, "message": truncate(str(event.get("message") or ""), 200),
            })
    return {
        "used": dict(used),
        "limits": limits,
        "per_day": per_day,
        "events": dict(kinds),
        "fallbacks": int(kinds.get("request_failed", 0) + kinds.get("quota_exhausted", 0) + kinds.get("invalid_json", 0)),
        "failures": failures[-20:],
    }


def _variety(
    editorial: dict[str, Any],
    state: StateStore,
    days: list[str],
) -> dict[str, Any]:
    from urllib.parse import urlsplit

    day_set = set(days)
    entities = dict(editorial.get("entities") or {})
    published_types = dict(editorial.get("published_types") or {})
    published_languages = dict(editorial.get("published_languages") or {})
    types = published_types or dict(editorial.get("types") or {})
    repeated_entities = {name: count for name, count in sorted(entities.items(), key=lambda pair: -pair[1]) if count > 1}
    source_mix: Counter[str] = Counter()
    history = state.data.get("published_history") if isinstance(state.data.get("published_history"), list) else []
    for entry in history:
        if not isinstance(entry, dict):
            continue
        by_day = entry.get("published_by_day") if isinstance(entry.get("published_by_day"), dict) else {}
        entry_days = {str(value) for value in by_day.values()} or {str(entry.get("day") or "")}
        if not (entry_days & day_set):
            continue
        source_url = str(entry.get("source") or "")
        host = urlsplit(source_url).netloc.lower() if is_http_url(source_url) else ""
        source_mix[host or "بدون منبع"] += 1
    total_types = sum(types.values())
    top_type_share = (max(types.values()) / total_types) if total_types else 0.0
    total_entities = sum(entities.values())
    top_entity_share = (max(entities.values()) / total_entities) if total_entities else 0.0
    angle_count = len(editorial.get("angles") or {})
    score = 100.0
    if total_types:
        score -= 35.0 * max(0.0, (top_type_share - 0.5) / 0.5)
    if total_entities:
        score -= 25.0 * max(0.0, (top_entity_share - 0.35) / 0.65)
    if total_types >= 2 and len(types) <= 1:
        score -= 15.0
    if angle_count <= 1 and total_types >= 2:
        score -= 10.0
    if repeated_entities:
        score -= min(20.0, 5.0 * len(repeated_entities))
    return {
        "score": round(max(0.0, min(100.0, score)), 1),
        "types": types,
        "published_types": published_types,
        "published_languages": published_languages,
        "top_type_share": round(top_type_share, 3),
        "angles_generated": angle_count,
        "entities": entities,
        "repeated_entities": repeated_entities,
        "source_mix": dict(source_mix),
        "needs_more_variety": score < 70.0,
    }


def _assisted_packs(cfg: Config, state: StateStore, days: list[str]) -> list[dict[str, Any]]:
    day_set = set(days)
    rows: list[dict[str, Any]] = []
    try:
        packs = load_packs(cfg, limit=60)
    except Exception:  # noqa: BLE001 - pack listing is best-effort
        packs = []
    for pack in packs:
        stamp = parse_iso(pack.get("created_at"))
        day_key = cfg.local_day(ensure_aware(stamp)) if stamp is not None else ""
        if day_key not in day_set:
            continue
        rows.append({
            "id": str(pack.get("id") or ""),
            "platform": str(pack.get("platform") or ""),
            "post_id": str(pack.get("post_id") or ""),
            "title": truncate(str(pack.get("title") or ""), 120),
            "reason": truncate(str(pack.get("reason") or ""), 220),
            "created_at": pack.get("created_at"),
            "media_required": bool(pack.get("media_required")),
            "notified": bool(pack.get("notified")),
        })
    # Queue variants marked assisted also count, even if the pack file was pruned.
    queue_rows = state.data.get("assisted_packs") if isinstance(state.data.get("assisted_packs"), list) else []
    del queue_rows  # state keeps packs only on disk; queue is passed separately below if needed
    rows.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    return rows[:40]


def _pending_verification(cfg: Config, now: datetime) -> dict[str, Any]:
    kb = ToolsKB.load(cfg.path("tools"))
    stale = [tool for tool in kb.for_dashboard(now) if tool.get("stale")]
    items = [{
        "id": str(tool.get("id") or ""),
        "name": str(tool.get("name") or ""),
        "name_fa": str(tool.get("name_fa") or ""),
        "verified": bool(tool.get("verified")),
        "verified_at": tool.get("verified_at"),
        "access_iran": str(tool.get("access_iran") or "unknown"),
        "access_verified": bool(tool.get("access_verified")),
    } for tool in stale]
    return {"count": len(items), "items": items[:30]}


def _tomorrow_plan(
    cfg: Config,
    state: StateStore,
    queue: QueueStore | None,
    now: datetime,
) -> dict[str, Any]:
    tomorrow = (parse_day(cfg.local_day(now)) + timedelta(days=1)).isoformat()
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    if queue is not None:
        for post in queue.posts:
            for platform, variant in post.variants.items():
                if not variant.is_live or not variant.scheduled_at:
                    continue
                stamp = parse_iso(variant.scheduled_at)
                if stamp is None or cfg.local_day(ensure_aware(stamp)) != tomorrow:
                    continue
                key = (post.id, platform)
                if key in seen:
                    continue
                seen.add(key)
                entries.append({
                    "post_id": post.id,
                    "title": truncate(post.title or post.id, 120),
                    "language": post.language,
                    "platform": platform,
                    "at": variant.scheduled_at,
                    "status": variant.status,
                    "origin": "queue",
                })
    plan = state.data.get("plan") if isinstance(state.data.get("plan"), dict) else {}
    bucket = plan.get(tomorrow)
    if isinstance(bucket, dict):
        for item in bucket.get("posts") or []:
            if not isinstance(item, dict):
                continue
            slots = item.get("slots") if isinstance(item.get("slots"), dict) else {}
            for platform, at in slots.items():
                key = (str(item.get("post_id") or ""), str(platform))
                if key in seen:
                    continue
                seen.add(key)
                entries.append({
                    "post_id": str(item.get("post_id") or ""),
                    "title": truncate(str(item.get("title") or item.get("post_id") or ""), 120),
                    "language": str(item.get("language") or ""),
                    "platform": str(platform),
                    "at": str(at or ""),
                    "status": "planned",
                    "origin": "plan",
                })
    entries.sort(key=lambda row: str(row.get("at") or ""))
    return {"day": tomorrow, "posts": entries[:30]}


def _trending(state: StateStore, days: list[str]) -> list[dict[str, Any]]:
    raw = state.data.get("trending")
    day_set = set(days)
    topics: list[dict[str, Any]] = []
    if isinstance(raw, dict) and str(raw.get("day") or "") in day_set:
        topics = [topic for topic in (raw.get("topics") or []) if isinstance(topic, dict)]
    return topics[:12]


def _suggestions(
    metrics: dict[str, int],
    alerts: list[dict[str, str]],
    pending: dict[str, Any],
    linked: list[dict[str, Any]],
    assisted: list[dict[str, Any]],
    growth: dict[str, Any],
) -> list[str]:
    out: list[str] = []
    codes = {str(alert.get("code")) for alert in alerts}
    if pending.get("count"):
        out.append("ابزارهای تأییدنشده/کهنه را با /verify بررسی و تاریخ تأییدشان را به‌روز کن.")
    if codes & {"sources", "no_publish"}:
        out.append("فیدهای ناموفق یا مسدود را بررسی کن و یادداشت برنامه‌ریزی برای موضوع‌های جایگزین ثبت کن.")
    if codes & {"failed_sends", "geo_blocked"}:
        out.append("خطاهای ارسال را از صف و سلامت پلتفرم‌ها بررسی کن؛ بسته‌های دستی را دستی منتشر و سپس /skip کن.")
    if assisted:
        out.append("بسته‌های آمادهٔ انتشار دستی را در چت ادمین/داشبورد کپی و پس از انتشار ببند.")
    if codes & {"needs_verification"}:
        out.append("پست‌های «نیازمند راستی‌آزمایی» را پیش از تأیید بازبینی کن.")
    if not growth.get("platforms"):
        out.append("تعداد اعضای کانال‌ها را با /growth TELEGRAM 120 ثبت کن تا نمودار رشد کامل شود.")
    if not linked and not assisted:
        out.append("امروز لینک انتشار ثبت نشد؛ هدف انتشار بعدی را بررسی و صف را با /now یا /ok به جریان بینداز.")
    if len(out) < 2:
        out.append("تنوع نوع پست و موضوع را بالا نگه دار و یادداشت‌ها را برای چرخهٔ بعدی ذخیره کن.")
    if len(out) < 2:
        out.append("گزارش هفتگی را مرور کن و یک موضوع پرتکرار را به راهنمای عملی تبدیل کن.")
    return out[:3]


def _queue_snapshot(queue: QueueStore | None) -> dict[str, Any] | None:
    if queue is None:
        return None
    statuses = queue.status_counts()
    return {"live": len(queue.live()), "statuses": statuses}


def growth_series(
    state: StateStore,
    *,
    limit: int = 30,
    end_day: str | None = None,
    platforms: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Ascending growth snapshots for dashboard charts (last ``limit`` days)."""
    growth = state.data.get("growth") if isinstance(state.data.get("growth"), dict) else {}
    allowed = {str(name) for name in (platforms or [])}
    rows: list[dict[str, Any]] = []
    for day in sorted(growth):
        day_key = str(day)[:10]
        if end_day and day_key > end_day:
            continue
        bucket = growth.get(day)
        if not isinstance(bucket, dict):
            continue
        clean: dict[str, int] = {}
        for platform, value in bucket.items():
            name = str(platform)
            if allowed and name not in allowed:
                continue
            try:
                clean[name] = int(value)
            except (TypeError, ValueError):
                continue
        if not clean:
            continue
        rows.append({
            "day": day_key,
            "platforms": clean,
            "total": sum(clean.values()),
        })
    max_items = max(1, int(limit or 1))
    rows.sort(key=lambda row: row["day"])
    return rows[-max_items:]


# ---------------------------------------------------------------------------
# Report builder
# ---------------------------------------------------------------------------
def build_report(
    cfg: Config,
    state: StateStore,
    kind: str = "daily",
    day: str | date | None = None,
    *,
    queue: QueueStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build a report dict in memory. ``day`` is the period end (Tehran day)."""
    kind = str(kind or "daily").strip().lower()
    if kind not in REPORT_KINDS:
        raise ConfigError(f"unknown report kind {kind!r}; use daily or weekly")
    now = ensure_aware(now or utcnow())
    if day is None:
        end_date = parse_day(cfg.local_day(now))
    elif isinstance(day, date):
        end_date = day
    else:
        end_date = parse_day(day)
    start_date = end_date - timedelta(days=6) if kind == "weekly" else end_date
    days = _period_days(start_date, end_date)

    totals, platform_rows = _daily_totals(state, days)
    editorial = _editorial(state, days)
    sources = _sources(state, days)
    growth = _growth_snapshot(state, start_date, end_date)
    event_rows = _event_rows(cfg, state, days)
    event_counts = _platform_events(cfg, state, days, platform_rows, rows=event_rows)

    # Platform health + growth merged into one row per platform.
    known_names: list[str] = []
    for name in list(cfg.platform_names()) + sorted(platform_rows):
        if name not in known_names:
            known_names.append(name)
    platforms: dict[str, dict[str, Any]] = {}
    geo_platforms: list[str] = []
    for name in known_names:
        row = dict(platform_rows.get(name) or {key: 0 for key in METRIC_KEYS})
        for key in METRIC_KEYS:
            row.setdefault(key, 0)
        health = state.platform_health(name)
        row["health"] = {
            "status": str(health.get("status") or "unknown"),
            "ok": health.get("ok"),
            "checked_at": health.get("checked_at"),
            "message": truncate(str(health.get("message") or ""), 160),
        }
        if row["health"]["status"] == "geo_blocked":
            geo_platforms.append(name)
        row["growth"] = growth["platforms"].get(name)
        row["events"] = dict(row.get("events") or {})
        platforms[name] = row

    metrics = {
        **{key: int(totals.get(key, 0)) for key in METRIC_KEYS},
        "generated": int(editorial.get("generated", 0)),
        "rejected": int(editorial.get("rejected", 0)),
        "editor_errors": int(editorial.get("errors", 0)),
        "needs_verification": int(editorial.get("needs_verification", 0)),
        "sources_worked": int(sources.get("worked", 0)),
        "sources_failed": int(sources.get("failed", 0)),
        "sources_blocked": int(sources.get("blocked", 0)),
        "source_items": int(sources.get("items", 0)),
    }

    queue_info = _queue_snapshot(queue)
    alerts: list[dict[str, str]] = []
    if metrics["failed"]:
        alerts.append({"code": "failed_sends", "level": "danger", "message": f"{metrics['failed']} ارسال ناموفق در این دوره ثبت شد؛ لاگ پلتفرم‌ها را ببین."})
    if metrics["assisted"]:
        alerts.append({"code": "assisted", "level": "warn", "message": f"{metrics['assisted']} مورد به بستهٔ آمادهٔ انتشار دستی تبدیل شد؛ بسته‌ها را در چت ادمین/داشبورد ببین."})
    if geo_platforms:
        alerts.append({"code": "geo_blocked", "level": "warn", "message": "پلتفرم‌های علامت‌خوردهٔ geo-block: " + "، ".join(_fa_platform(name) for name in geo_platforms)})
    if metrics["sources_failed"] or metrics["sources_blocked"]:
        alerts.append({"code": "sources", "level": "warn", "message": f"منابع: {metrics['sources_failed']} ناموفق و {metrics['sources_blocked']} مسدود در این دوره."})
    if metrics["rejected"]:
        alerts.append({"code": "rejected", "level": "info", "message": f"{metrics['rejected']} پیش‌نویس در کنترل کیفیت رد شد."})
    if metrics["needs_verification"]:
        alerts.append({"code": "needs_verification", "level": "warn", "message": f"{metrics['needs_verification']} پست برچسب «نیازمند راستی‌آزمایی» دارد؛ ابزارها را با /verify تأیید کن."})
    if queue_info:
        statuses = queue_info.get("statuses") or {}
        if statuses.get("needs_image"):
            alerts.append({"code": "needs_image", "level": "info", "message": f"{statuses['needs_image']} نسخه در صف «نیاز به عکس» است."})
        if statuses.get("awaiting_approval"):
            alerts.append({"code": "awaiting_approval", "level": "info", "message": f"{statuses['awaiting_approval']} نسخه در انتظار تأیید است."})
    for name, row in platforms.items():
        growth_row = row.get("growth")
        if growth_row and isinstance(growth_row.get("delta"), int) and growth_row["delta"] < 0:
            alerts.append({"code": "growth_drop", "level": "warn", "message": f"رشد {_fa_platform(name)} منفی بود ({growth_row['delta']})."})
    if kind == "daily" and not metrics["published"] and not metrics["failed"] and not metrics["skipped"] and not metrics["assisted"] and (metrics["planned"] or metrics["generated"]):
        alerts.append({"code": "no_publish", "level": "info", "message": "در این روز پستی منتشر نشد؛ شاید پست‌ها در انتظار تأیید یا زمان‌بندی آینده‌اند."})

    period_text = str(start_date) if kind == "daily" else f"{start_date} تا {end_date}"
    label = "روزانه" if kind == "daily" else "هفتگی"
    lines = [
        f"📊 گزارش {label} لومینا — {period_text}",
        f"✅ منتشرشده: {metrics['published']} | ❌ ناموفق: {metrics['failed']} | ⏭ حذف‌شده: {metrics['skipped']} | 🤝 دستی: {metrics['assisted']} | 🗓 برنامه‌ریزی: {metrics['planned']}",
        f"✍️ تولید: {metrics['generated']} | رد: {metrics['rejected']} | خطا: {metrics['editor_errors']} | نیازمند راستی‌آزمایی: {metrics['needs_verification']}",
        f"📰 منابع: سالم {metrics['sources_worked']} | ناموفق {metrics['sources_failed']} | مسدود {metrics['sources_blocked']} | موارد {metrics['source_items']}",
    ]
    growth_bits: list[str] = []
    for name, row in platforms.items():
        gr = row.get("growth")
        if not gr:
            continue
        text = f"{_fa_platform(name)} {gr['latest']}"
        if gr.get("baseline_day") != gr.get("latest_day"):
            text += f" ({gr['delta']:+d})"
        growth_bits.append(text)
    if growth_bits:
        lines.append("📈 رشد اعضا: " + "، ".join(growth_bits))
    if alerts:
        lines.append("⚠️ نکته‌ها:")
        for alert in alerts[:8]:
            lines.append("• " + alert["message"][:220])
    summary = "\n".join(lines)[:2500]

    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "kind": kind,
        "date": end_date.isoformat(),
        "period_start": start_date.isoformat(),
        "period_end": end_date.isoformat(),
        "generated_at": to_iso(now),
        "timezone": cfg.timezone_name,
        "summary": summary,
        "metrics": metrics,
        "platforms": platforms,
        "editorial": editorial,
        "sources": sources,
        "events": event_counts,
        "growth": growth,
        "alerts": alerts,
    }
    linked = _published_links(cfg, state, queue, days)
    failures = [
        {"platform": row["platform"], "kind": row["kind"], "day": row["day"], "at": row["at"], "message": row["message"]}
        for row in event_rows
        if row["kind"] in ("failed", "geo_blocked", "retry", "error")
    ][-30:]
    skipped_reasons = [
        {"platform": row["platform"], "kind": row["kind"], "day": row["day"], "at": row["at"], "message": row["message"]}
        for row in event_rows
        if row["kind"] in ("skipped", "expired")
    ][-30:]
    llm_usage = _llm_usage(cfg, state, days)
    variety = _variety(editorial, state, days)
    assisted_packs = _assisted_packs(cfg, state, days)
    if queue is not None:
        queue_packs = []
        for post in queue.posts:
            for platform, variant in post.variants.items():
                if variant.status == "assisted" and variant.assisted_pack_id:
                    queue_packs.append({
                        "id": variant.assisted_pack_id, "platform": platform, "post_id": post.id,
                        "title": truncate(post.title or post.id, 120),
                        "reason": truncate(variant.last_error or "assisted mode", 220),
                        "created_at": variant.published_at or variant.scheduled_at,
                        "media_required": platform == "instagram", "notified": None,
                    })
        known = {(row["id"], row["platform"], row["post_id"]) for row in assisted_packs}
        for row in queue_packs:
            if (row["id"], row["platform"], row["post_id"]) not in known:
                assisted_packs.append(row)
    pending_verification = _pending_verification(cfg, now)
    tomorrow_plan = _tomorrow_plan(cfg, state, queue, now)
    trending = _trending(state, days)
    engagement = {
        "available": False,
        "reactions": [],
        "poll_results": [],
        "note": "دادهٔ واکنش‌ها و نتایج نظرسنجی از API پلتفرم‌ها دریافت نمی‌شود؛ این بخش فقط جای آماده برای ورود دستی/آینده است.",
    }
    suggestions = _suggestions(metrics, alerts, pending_verification, linked, assisted_packs, growth)
    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "kind": kind,
        "date": end_date.isoformat(),
        "period_start": start_date.isoformat(),
        "period_end": end_date.isoformat(),
        "generated_at": to_iso(now),
        "timezone": cfg.timezone_name,
        "summary": summary,
        "metrics": metrics,
        "platforms": platforms,
        "editorial": editorial,
        "variety": variety,
        "sources": sources,
        "events": event_counts,
        "growth": growth,
        "alerts": alerts,
        "links": linked,
        "published_links": linked,
        "failures": failures,
        "skipped_reasons": skipped_reasons,
        "llm": llm_usage,
        "engagement": engagement,
        "trending": trending,
        "tomorrow_plan": tomorrow_plan,
        "pending_verification": pending_verification,
        "assisted_packs": assisted_packs[:40],
        "suggestions": suggestions,
    }
    if queue_info is not None:
        report["queue"] = queue_info
    report["file"] = report_filename(report)
    return report


# ---------------------------------------------------------------------------
# Persistence / scheduling
# ---------------------------------------------------------------------------
def write_report(cfg: Config, report: dict[str, Any], *, force: bool = False) -> bool:
    """Write a report atomically. Returns True when the file was written."""
    path = report_path(cfg, report)
    if path.exists() and not force:
        return False
    atomic_write_json(path, report)
    return True


def record_report(state: StateStore, report: dict[str, Any], *, now: datetime | None = None) -> None:
    """Update state.reports metadata (delegates to the StateStore helper)."""
    state.record_report(report, now=now)


def generate_report(
    cfg: Config,
    state: StateStore,
    kind: str = "daily",
    day: str | date | None = None,
    *,
    queue: QueueStore | None = None,
    now: datetime | None = None,
    write: bool = True,
    force: bool = False,
) -> dict[str, Any]:
    """Build (+ persist + record + prune when ``write``) one report."""
    report = build_report(cfg, state, kind=kind, day=day, queue=queue, now=now)
    if not write:
        return report
    written = write_report(cfg, report, force=force)
    stored = report
    if not written:
        try:
            existing = load_json(report_path(cfg, report), None)
        except (ValueError, OSError):
            existing = None
        if isinstance(existing, dict):
            existing.setdefault("file", report["file"])
            stored = existing
    record_report(state, stored, now=now)
    prune_reports(cfg, now=now)
    return stored


def prune_reports(cfg: Config, *, now: datetime | None = None, keep_days: int | None = None, max_files: int | None = None) -> int:
    """Remove old report JSON files by period end date / file count."""
    directory = cfg.path("reports_dir")
    if not directory.exists():
        return 0
    now = ensure_aware(now or utcnow())
    keep = int(keep_days if keep_days is not None else cfg.get_int("reports.keep_days", 30))
    max_count = int(max_files if max_files is not None else cfg.get_int("reports.max_files", 30))
    cutoff = (now.astimezone(cfg.tz).date() - timedelta(days=max(1, keep))).isoformat()
    files: list[tuple[str, Path]] = []
    for path in directory.glob("*.json"):
        prefix = path.name[:10]
        try:
            date.fromisoformat(prefix)
        except ValueError:
            continue
        files.append((prefix, path))
    files.sort(key=lambda pair: (pair[0], pair[1].name))
    removed = 0
    for prefix, path in files:
        if prefix < cutoff:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    remaining = [(prefix, path) for prefix, path in files if path.exists()]
    limit = max(1, max_count)
    if len(remaining) > limit:
        for _, path in remaining[: len(remaining) - limit]:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def run_due_reports(
    cfg: Config,
    state: StateStore,
    *,
    queue: QueueStore | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Generate the reports that are due at ``now`` (scheduled workflow).

    Daily: yesterday's Tehran-local day, once.
    Weekly: on Saturday local time, the previous Saturday..Friday week, once.
    Returns ``[{"report": ..., "file": ..., "written": bool}]``.
    """
    if not cfg.get_bool("reports.enabled", True):
        return []
    now = ensure_aware(now or utcnow())
    local_today = parse_day(cfg.local_day(now))
    reports_state = state.data.get("reports") if isinstance(state.data.get("reports"), dict) else {}
    last_daily = str(reports_state.get("last_daily_date") or "")
    last_weekly = str(reports_state.get("last_weekly_date") or "")
    pending: list[tuple[str, str]] = []
    yesterday = (local_today - timedelta(days=1)).isoformat()
    if last_daily < yesterday:
        pending.append(("daily", yesterday))
    if cfg.get_bool("reports.weekly", True) and local_today.weekday() == 5:
        week_end = (local_today - timedelta(days=1)).isoformat()
        if last_weekly < week_end:
            pending.append(("weekly", week_end))
    results: list[dict[str, Any]] = []
    for kind, day in pending:
        report = build_report(cfg, state, kind=kind, day=day, queue=queue, now=now)
        written = False
        stored = report
        if not dry_run:
            written = write_report(cfg, report, force=force)
            if not written:
                try:
                    existing = load_json(report_path(cfg, report), None)
                except (ValueError, OSError):
                    existing = None
                if isinstance(existing, dict):
                    existing.setdefault("file", report["file"])
                    stored = existing
            record_report(state, stored, now=now)
        results.append({"kind": kind, "report": stored, "file": report_filename(report), "written": written})
    if not dry_run and results:
        prune_reports(cfg, now=now)
    return results
