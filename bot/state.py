"""Persistent state with schema versions and automatic migrations.

data/state.json is committed back to the repository by GitHub Actions. Every
write is atomic. Loading an older file runs the migration chain in
``MIGRATIONS`` step by step, so no manual edit is ever needed after an update.

Schema history:
  v1  initial: seen, quota, stats, paused, admin_offset, notes (plain strings)
  v2  multi-platform: platform_health, platform_paused, platform_events, daily
  v3  editorial memory: published_history, variety_log, angle/entity cooldowns,
      style memory, sources health, growth, tool checks, plan, command log
  v4  platform monthly usage (X thread/monthly cap), owner_inputs log
"""

from __future__ import annotations

import copy
import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from bot.models import Post
from bot.utils import atomic_write_json, canonical_url, ensure_aware, load_json, normalize_ws, parse_iso, short_hash, to_iso, utcnow

log = logging.getLogger(__name__)

STATE_SCHEMA_VERSION = 4

DEFAULT_STATE: dict[str, Any] = {
    "schema_version": STATE_SCHEMA_VERSION,
    "created_at": "",
    "updated_at": "",
    "first_run_at": None,
    "last_publish_at": None,
    "last_collect_at": None,
    "last_healthcheck_at": None,
    # sources / content pipeline (Part 2)
    "seen": {},
    "quota": {},
    "llm_cache": {},
    "llm_events": [],
    "sources_health": {},
    "sources_daily": {},
    "plan": {},
    "editor_log": {},
    # publishing
    "paused": False,
    "paused_at": None,
    "platform_paused": {},
    "admin_offset": 0,
    "admin_last_update_at": None,
    "stats": {
        "published": 0, "failed": 0, "skipped": 0, "assisted": 0,
        "collected": 0, "generated": 0, "commands": 0,
    },
    "daily": {},
    "platform_health": {},
    "platform_events": [],
    # editorial memory (used from Part 2)
    "published_history": [],
    "variety_log": {},
    "entity_cooldowns": {},
    "angle_usage": {},
    "proposed_angles": [],
    "owner_inputs": [],
    "platform_usage": {},
    "style": {"openings": [], "closings": [], "types": [], "emoji_sets": []},
    "notes": [],
    "reports": {
        "last_daily_date": None, "last_weekly_date": None, "last_summary": "",
        "last_report_at": None, "last_kind": "", "last_file": "",
    },
    "growth": {},
    "tool_checks": {},
    "feedback": {},
    "dashboard_command_log": [],
}


# ---------------------------------------------------------------------------
# Migration chain: each function upgrades raw data from v(N-1) to v(N)
# ---------------------------------------------------------------------------
def _migrate_to_v1(raw: dict[str, Any]) -> dict[str, Any]:
    """v0 (no schema_version) -> v1: normalise base keys and notes."""
    stamp = to_iso(utcnow())
    raw.setdefault("created_at", stamp)
    for key, default in (
        ("seen", {}), ("quota", {}), ("stats", {}),
    ):
        if not isinstance(raw.get(key), dict):
            raw[key] = copy.deepcopy(default)
    if "last_publish" in raw and "last_publish_at" not in raw:
        raw["last_publish_at"] = raw.pop("last_publish")
    notes = raw.get("notes")
    if isinstance(notes, list):
        converted: list[dict[str, Any]] = []
        for item in notes:
            if isinstance(item, dict):
                converted.append({"at": str(item.get("at") or stamp), "text": str(item.get("text") or ""), "source": str(item.get("source") or "legacy")})
            elif str(item).strip():
                converted.append({"at": stamp, "text": str(item).strip(), "source": "legacy"})
        raw["notes"] = converted
    else:
        raw["notes"] = []
    raw.setdefault("paused", False)
    raw.setdefault("admin_offset", 0)
    return raw


def _migrate_to_v2(raw: dict[str, Any]) -> dict[str, Any]:
    """v1 -> v2: multi-platform health, per-platform pause, daily counters."""
    raw.setdefault("platform_health", {})
    raw.setdefault("platform_paused", {})
    raw.setdefault("platform_events", [])
    raw.setdefault("daily", {})
    raw.setdefault("admin_last_update_at", None)
    return raw


def _migrate_to_v3(raw: dict[str, Any]) -> dict[str, Any]:
    """v2 -> v3: editorial memory, sources health, growth, tool checks."""
    raw.setdefault("published_history", [])
    raw.setdefault("variety_log", {})
    raw.setdefault("entity_cooldowns", {})
    raw.setdefault("angle_usage", {})
    raw.setdefault("proposed_angles", [])
    raw.setdefault("style", {"openings": [], "closings": [], "types": [], "emoji_sets": []})
    raw.setdefault("editor_log", {})
    raw.setdefault("plan", {})
    raw.setdefault("sources_health", {})
    raw.setdefault("sources_daily", {})
    raw.setdefault("growth", {})
    raw.setdefault("tool_checks", {})
    raw.setdefault("dashboard_command_log", [])
    raw.setdefault("first_run_at", raw.get("created_at") or None)
    raw.setdefault("last_healthcheck_at", None)
    raw.setdefault("reports", {"last_daily_date": None, "last_weekly_date": None, "last_summary": ""})
    raw.setdefault("feedback", {})
    raw.setdefault("seen", {})
    raw.setdefault("quota", {})
    raw.setdefault("llm_cache", {})
    raw.setdefault("llm_events", [])
    return raw


def _migrate_to_v4(raw: dict[str, Any]) -> dict[str, Any]:
    """v3 -> v4: monthly platform usage counters and owner input log."""
    raw.setdefault("platform_usage", {})
    raw.setdefault("owner_inputs", [])
    raw.setdefault("proposed_angles", [])
    return raw


MIGRATIONS = {
    1: _migrate_to_v1,
    2: _migrate_to_v2,
    3: _migrate_to_v3,
    4: _migrate_to_v4,
}


def migrate_state(raw: Any) -> dict[str, Any]:
    """Run all pending migrations. Never mutates the caller's dict."""
    data = copy.deepcopy(raw) if isinstance(raw, dict) else {}
    try:
        version = int(data.get("schema_version") or 0)
    except (TypeError, ValueError):
        version = 0
    if version > STATE_SCHEMA_VERSION:
        log.warning(
            "state.json schema_version=%s is newer than this bot (%s); keeping known fields",
            version, STATE_SCHEMA_VERSION,
        )
        return data
    if version == 1:
        # v1 files still use the old legacy shapes (plain-string notes,
        # last_publish key); normalise them just like the v0 -> v1 migration.
        data = _migrate_to_v1(data)
    while version < STATE_SCHEMA_VERSION:
        target = version + 1
        migration = MIGRATIONS.get(target)
        if migration is not None:
            data = migration(data)
        version = target
        data["schema_version"] = version
    return data


def merge_state_defaults(data: dict[str, Any]) -> dict[str, Any]:
    """Fill in missing keys / wrong types without losing user data."""
    merged = copy.deepcopy(DEFAULT_STATE)
    for key, value in data.items():
        default = merged.get(key)
        if isinstance(default, dict):
            if isinstance(value, dict):
                merged[key] = {**default, **copy.deepcopy(value)}
            else:
                log.warning("state.%s has wrong type %s; using default", key, type(value).__name__)
        elif isinstance(default, list):
            if isinstance(value, list):
                merged[key] = copy.deepcopy(value)
            else:
                log.warning("state.%s has wrong type %s; using default", key, type(value).__name__)
        elif key == "schema_version":
            merged[key] = STATE_SCHEMA_VERSION
        else:
            merged[key] = value
    merged["schema_version"] = STATE_SCHEMA_VERSION
    return merged


class StateStore:
    def __init__(self, path: Path, data: dict[str, Any] | None = None) -> None:
        self.path = Path(path)
        self.data = merge_state_defaults(migrate_state(data or {}))

    # -- persistence ------------------------------------------------------
    @classmethod
    def load(cls, path: Path) -> "StateStore":
        raw: dict[str, Any] | None = None
        path = Path(path)
        if path.exists():
            try:
                loaded = load_json(path, None)
                if isinstance(loaded, dict):
                    raw = loaded
                else:
                    log.warning("State file %s is not an object, starting fresh", path)
            except (ValueError, OSError) as exc:
                backup = path.with_suffix(path.suffix + ".corrupt")
                try:
                    path.replace(backup)
                    log.error("Corrupt state moved to %s: %s", backup, exc)
                except OSError:
                    log.error("Corrupt state file %s: %s", path, exc)
        store = cls(path, raw)
        if raw is None:
            store.data["created_at"] = to_iso(utcnow())
        return store

    def save(self) -> None:
        now = to_iso(utcnow())
        if not self.data.get("created_at"):
            self.data["created_at"] = now
        self.data["updated_at"] = now
        self.data["schema_version"] = STATE_SCHEMA_VERSION
        atomic_write_json(self.path, self.data)

    # -- first run --------------------------------------------------------
    def ensure_first_run(self, now: datetime | None = None) -> None:
        if not self.data.get("first_run_at"):
            self.data["first_run_at"] = to_iso(now or utcnow())

    # -- seen items (Part 2 sources) --------------------------------------
    @staticmethod
    def _seen_keys(source: str, source_id: str, url: str) -> list[str]:
        keys: list[str] = []
        if source_id:
            keys.append(f"{source}:{source_id}")
        canonical = canonical_url(url)
        if canonical:
            keys.append(f"url:{short_hash(canonical)}")
        return keys

    def is_seen(self, source: str, source_id: str, url: str) -> bool:
        return any(key in self.data["seen"] for key in self._seen_keys(source, source_id, url))

    def mark_seen(self, source: str, source_id: str, url: str, when: datetime | None = None) -> None:
        stamp = to_iso(when or utcnow())
        for key in self._seen_keys(source, source_id, url):
            self.data["seen"][key] = stamp

    # -- LLM quota / cache (Part 2 uses these; Part 1 exposes them for tests)
    def quota_used(self, provider: str, day: str) -> int:
        try:
            return int(self.data["quota"].get(day, {}).get(provider, 0))
        except (TypeError, ValueError, AttributeError):
            return 0

    def quota_consume(self, provider: str, day: str) -> int:
        bucket = self.data["quota"].setdefault(day, {})
        bucket[provider] = int(bucket.get(provider, 0)) + 1
        return bucket[provider]

    def quota_set(self, provider: str, day: str, value: int) -> None:
        self.data["quota"].setdefault(day, {})[provider] = int(value)

    def quota_day(self, day: str) -> dict[str, int]:
        bucket = self.data["quota"].get(day)
        if not isinstance(bucket, dict):
            return {}
        result: dict[str, int] = {}
        for key, value in bucket.items():
            try:
                result[str(key)] = int(value)
            except (TypeError, ValueError):
                continue
        return result

    def record_llm_event(self, kind: str, message: str, provider: str = "", now: datetime | None = None) -> None:
        events = self.data.setdefault("llm_events", [])
        events.append({"at": to_iso(now or utcnow()), "kind": kind, "provider": provider, "message": str(message)[:300]})
        self.data["llm_events"] = events[-50:]

    # -- stats / daily counters -------------------------------------------
    def bump(self, name: str, amount: int = 1) -> None:
        stats = self.data.setdefault("stats", {})
        try:
            stats[name] = int(stats.get(name, 0)) + int(amount)
        except (TypeError, ValueError):
            stats[name] = int(amount)

    def bump_daily(self, platform: str, metric: str, day: str, amount: int = 1) -> int:
        """daily[day][metric][platform] += amount; metrics: published, failed, skipped, assisted, planned."""
        daily = self.data.setdefault("daily", {})
        bucket = daily.setdefault(day, {})
        metric_bucket = bucket.setdefault(metric, {})
        try:
            metric_bucket[platform] = int(metric_bucket.get(platform, 0)) + int(amount)
        except (TypeError, ValueError):
            metric_bucket[platform] = int(amount)
        return metric_bucket[platform]

    def daily_counts(self, day: str) -> dict[str, dict[str, int]]:
        bucket = self.data.get("daily", {}).get(day)
        if not isinstance(bucket, dict):
            return {}
        result: dict[str, dict[str, int]] = {}
        for metric, platforms in bucket.items():
            if not isinstance(platforms, dict):
                continue
            result[str(metric)] = {}
            for platform, value in platforms.items():
                try:
                    result[str(metric)][str(platform)] = int(value)
                except (TypeError, ValueError):
                    continue
        return result

    # -- pause / resume ---------------------------------------------------
    @property
    def paused(self) -> bool:
        return bool(self.data.get("paused", False))

    def is_paused(self, platform: str | None = None) -> bool:
        if self.paused:
            return True
        if not platform:
            return False
        return bool((self.data.get("platform_paused") or {}).get(platform, False))

    def is_platform_paused(self, platform: str) -> bool:
        return bool((self.data.get("platform_paused") or {}).get(platform, False))

    def set_paused(self, value: bool, platform: str | None = None, now: datetime | None = None) -> None:
        if platform:
            self.data.setdefault("platform_paused", {})[platform] = bool(value)
            return
        self.data["paused"] = bool(value)
        self.data["paused_at"] = to_iso(now or utcnow()) if value else None

    # -- admin polling offset --------------------------------------------
    def get_admin_offset(self) -> int:
        try:
            return max(0, int(self.data.get("admin_offset") or 0))
        except (TypeError, ValueError):
            return 0

    def set_admin_offset(self, offset: int, now: datetime | None = None) -> None:
        self.data["admin_offset"] = max(0, int(offset))
        self.data["admin_last_update_at"] = to_iso(now or utcnow())

    # -- notes ------------------------------------------------------------
    def add_note(self, text: str, *, source: str = "admin", limit: int = 20, now: datetime | None = None) -> dict[str, Any]:
        note = {"at": to_iso(now or utcnow()), "text": str(text).strip()[:1000], "source": source}
        notes = self.data.setdefault("notes", [])
        notes.append(note)
        self.data["notes"] = notes[-max(1, int(limit)):]
        return note

    def recent_notes(self, limit: int = 20) -> list[dict[str, Any]]:
        notes = self.data.get("notes") or []
        return [note for note in notes if isinstance(note, dict)][-max(1, int(limit)):]

    # -- platform health --------------------------------------------------
    def platform_health(self, platform: str) -> dict[str, Any]:
        value = (self.data.get("platform_health") or {}).get(platform)
        return value if isinstance(value, dict) else {"status": "unknown", "ok": None, "checked_at": None}

    def record_health(self, platform: str, result: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
        """result keys: ok (bool), error_kind, message, latency_ms, details."""
        stamp = to_iso(now or utcnow())
        previous = self.platform_health(platform)
        ok = bool(result.get("ok"))
        error_kind = str(result.get("error_kind") or "")
        status = "ok" if ok else (error_kind or "error")
        entry = {
            "status": status,
            "ok": ok,
            "checked_at": stamp,
            "last_ok_at": stamp if ok else previous.get("last_ok_at"),
            "error_kind": "" if ok else error_kind,
            "message": str(result.get("message") or "")[:300],
            "latency_ms": int(result.get("latency_ms") or 0),
            "details": dict(result.get("details") or {}) if isinstance(result.get("details"), dict) else {},
        }
        self.data.setdefault("platform_health", {})[platform] = entry
        return entry

    def is_geo_blocked(self, platform: str) -> bool:
        return str(self.platform_health(platform).get("status") or "") == "geo_blocked"

    def record_platform_event(self, platform: str, kind: str, message: str, now: datetime | None = None) -> None:
        events = self.data.setdefault("platform_events", [])
        events.append({"at": to_iso(now or utcnow()), "platform": platform, "kind": kind, "message": str(message)[:300]})
        self.data["platform_events"] = events[-100:]

    # -- editorial memory -------------------------------------------------
    @staticmethod
    def _day_of(when: datetime | None) -> str:
        return ensure_aware(when or utcnow()).date().isoformat()

    def _post_text(self, post: Post) -> str:
        chunks: list[str] = [post.title]
        for block in post.body_blocks:
            kind = str(block.get("kind") or "")
            if kind in ("paragraph", "heading", "code", "quote"):
                chunks.append(str(block.get("text") or ""))
            elif kind == "list":
                chunks.extend(str(item) for item in (block.get("items") or []))
        return "\n".join(chunk for chunk in chunks if chunk).strip()[:4000]

    def record_published(
        self,
        post: Post,
        platform: str,
        *,
        now: datetime | None = None,
        day: str | None = None,
        history_limit: int = 200,
        link: str = "",
        external_id: str = "",
    ) -> dict[str, Any]:
        """Update history, variety log, cooldowns and style memory."""
        stamp = to_iso(now or utcnow())
        day = day or self._day_of(now)
        text = self._post_text(post)
        history = [item for item in (self.data.get("published_history") or []) if isinstance(item, dict)]
        entry = next((item for item in history if item.get("id") == post.id), None)
        if entry is None:
            entry = {
                "id": post.id,
                "day": day,
                "language": post.language,
                "type": post.type,
                "angle": post.angle,
                "entities": list(post.entities),
                "title": post.title[:300],
                "text": text,
                "source": str(post.source.get("url") or ""),
                "platforms": [],
                "published_at": stamp,
            }
            history.append(entry)
        platforms = entry.setdefault("platforms", [])
        # Count editorial variety only on the first successful platform for a post.
        first_success_for_post = len(platforms) == 0
        if platform not in platforms:
            platforms.append(platform)
        entry["published_at"] = entry.get("published_at") or stamp
        links = entry.setdefault("links", {})
        if not isinstance(links, dict):
            links = {}
            entry["links"] = links
        if link:
            links[str(platform)] = str(link)[:500]
        if external_id:
            entry.setdefault("external_ids", {})[str(platform)] = str(external_id)[:200]
        published_by_day = entry.setdefault("published_by_day", {})
        if isinstance(published_by_day, dict) and day:
            published_by_day[str(platform)] = day
        self.data["published_history"] = history[-max(1, history_limit):]

        if first_success_for_post:
            # First successful platform for this post: count variety once.
            variety = self.data.setdefault("variety_log", {}).setdefault(day, {"types": {}, "entities": {}, "angles": {}, "languages": {}})
            self._inc(variety.setdefault("types", {}), post.type)
            self._inc(variety.setdefault("languages", {}), post.language)
            if post.angle:
                self._inc(variety.setdefault("angles", {}), post.angle)
            for entity in post.entities:
                self._inc(variety.setdefault("entities", {}), entity.lower())

        # Cooldowns are day-granular (set semantics).
        if post.angle:
            self.data.setdefault("angle_usage", {})[post.angle.strip().lower()] = day
        for entity in post.entities:
            key = normalize_ws(entity).lower()
            if key:
                self.data.setdefault("entity_cooldowns", {})[key] = day

        style = self.data.setdefault("style", {})
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        opening = (post.title or (lines[0] if lines else "")).strip()[:240]
        closing = (lines[-1] if lines else "").strip()[:240]
        if opening:
            self._append_bounded(style.setdefault("openings", []), opening, 15)
        if closing:
            self._append_bounded(style.setdefault("closings", []), closing, 15)
        if post.type:
            self._append_bounded(style.setdefault("types", []), post.type, 15)
        return entry

    @staticmethod
    def _inc(bucket: dict[str, Any], key: str) -> None:
        try:
            bucket[key] = int(bucket.get(key, 0)) + 1
        except (TypeError, ValueError):
            bucket[key] = 1

    @staticmethod
    def _append_bounded(bucket: list[Any], value: Any, limit: int) -> None:
        bucket.append(value)
        del bucket[:-max(1, limit)]

    def entity_used_within(self, entity: str, days: int, today: date) -> bool:
        key = normalize_ws(entity).lower()
        raw = (self.data.get("entity_cooldowns") or {}).get(key)
        if not raw:
            return False
        try:
            used = date.fromisoformat(str(raw)[:10])
        except ValueError:
            return False
        return (today - used).days < max(1, int(days))

    def angle_used_within(self, angle_id: str, days: int, today: date) -> bool:
        key = normalize_ws(angle_id).lower()
        raw = (self.data.get("angle_usage") or {}).get(key)
        if not raw:
            return False
        try:
            used = date.fromisoformat(str(raw)[:10])
        except ValueError:
            return False
        return (today - used).days < max(1, int(days))

    def record_editor_log(self, day: str, payload: dict[str, Any]) -> None:
        """Merge one content cycle into the per-day editor log (keeps history)."""
        logs = self.data.setdefault("editor_log", {})
        key = str(day)
        existing = logs.get(key)
        if isinstance(existing, dict):
            merged = dict(existing)
            for list_key in ("generated", "rejected", "errors"):
                old_items = existing.get(list_key) if isinstance(existing.get(list_key), list) else []
                new_items = payload.get(list_key) if isinstance(payload.get(list_key), list) else []
                merged[list_key] = (list(old_items) + list(new_items))[-50:]
            for field_name, value in payload.items():
                if field_name not in ("generated", "rejected", "errors"):
                    merged[field_name] = value
            logs[key] = merged
        else:
            logs[key] = payload
        for old in sorted(logs)[:-14]:
            logs.pop(old, None)

    # -- sources health (Part 2 fills these; simple helpers for reports) --
    def record_sources_day(self, day: str, results: list[dict[str, Any]]) -> dict[str, Any]:
        summary = {"worked": 0, "failed": 0, "blocked": 0, "items": 0, "details": []}
        for result in results or []:
            if not isinstance(result, dict):
                continue
            status = str(result.get("status") or "failed")
            source = str(result.get("source") or "")
            items = int(result.get("items") or 0)
            summary["details"].append({
                "source": source, "status": status, "items": items,
                "error": str(result.get("error") or "")[:200],
            })
            summary["items"] += items
            if status == "ok":
                summary["worked"] += 1
            elif status == "blocked":
                summary["blocked"] += 1
            else:
                summary["failed"] += 1
            self.data.setdefault("sources_health", {})[source] = {
                "status": status,
                "items": items,
                "error": str(result.get("error") or "")[:200],
                "checked_at": to_iso(utcnow()),
            }
        self.data.setdefault("sources_daily", {})[str(day)] = summary
        for old in sorted(self.data.get("sources_daily", {}))[:-30]:
            self.data["sources_daily"].pop(old, None)
        return summary

    # -- growth / reports / tool checks / command log ---------------------
    def record_growth(self, day: str, platform: str, members: int) -> None:
        self.data.setdefault("growth", {}).setdefault(str(day), {})[platform] = int(members)

    def record_report(self, report: dict[str, Any], *, now: datetime | None = None) -> None:
        """Remember the latest generated report metadata in state.reports."""
        reports = self.data.setdefault("reports", {})
        if not isinstance(reports, dict):
            reports = {}
            self.data["reports"] = reports
        kind = str(report.get("kind") or "daily")
        period_end = str(report.get("period_end") or report.get("date") or "")
        if kind == "weekly":
            reports["last_weekly_date"] = period_end
        else:
            reports["last_daily_date"] = period_end
        reports["last_summary"] = str(report.get("summary") or "")[:2500]
        reports["last_report_at"] = str(report.get("generated_at") or to_iso(now or utcnow()))
        reports["last_kind"] = kind
        reports["last_file"] = str(report.get("file") or "")

    def set_tool_check(self, tool_id: str, status: str, *, now: datetime | None = None, by: str = "admin") -> None:
        self.data.setdefault("tool_checks", {})[tool_id] = {
            "status": str(status), "verified_at": to_iso(now or utcnow()), "by": by,
        }

    def record_command(self, command_id: str, action: str, ok: bool, message: str, *, now: datetime | None = None, by: str = "dashboard") -> None:
        log_entries = self.data.setdefault("dashboard_command_log", [])
        log_entries.append({
            "at": to_iso(now or utcnow()), "id": str(command_id), "action": str(action),
            "ok": bool(ok), "message": str(message)[:300], "by": by,
        })
        self.data["dashboard_command_log"] = log_entries[-50:]

    # -- platform usage (e.g. X monthly post/request cap) -----------------
    def platform_usage(self, platform: str, month: str) -> dict[str, Any]:
        usage = self.data.get("platform_usage")
        if not isinstance(usage, dict):
            return {}
        by_month = usage.get(str(platform))
        if not isinstance(by_month, dict):
            return {}
        entry = by_month.get(str(month))
        if not isinstance(entry, dict):
            return {}
        result = dict(entry)
        for key in ("posts", "requests"):
            try:
                result[key] = int(result.get(key, 0) or 0)
            except (TypeError, ValueError):
                result[key] = 0
        return result

    def record_platform_usage(
        self,
        platform: str,
        month: str,
        *,
        posts: int = 0,
        requests: int = 0,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        usage = self.data.setdefault("platform_usage", {})
        if not isinstance(usage, dict):
            usage = {}
            self.data["platform_usage"] = usage
        by_month = usage.setdefault(str(platform), {})
        if not isinstance(by_month, dict):
            by_month = {}
            usage[str(platform)] = by_month
        entry = by_month.get(str(month))
        if not isinstance(entry, dict):
            entry = {"posts": 0, "requests": 0}
        for key, amount in (("posts", posts), ("requests", requests)):
            try:
                entry[key] = int(entry.get(key, 0) or 0) + max(0, int(amount))
            except (TypeError, ValueError):
                entry[key] = max(0, int(amount))
        entry["updated_at"] = to_iso(now or utcnow())
        by_month[str(month)] = entry
        # Keep one year of monthly counters per platform.
        month_keys = sorted(by_month)
        for old in month_keys[:-12]:
            by_month.pop(old, None)
        return entry

    # -- owner input log + proposed angles --------------------------------
    def record_owner_input(
        self,
        *,
        text: str,
        kind: str,
        post_id: str,
        language: str,
        status: str = "awaiting_approval",
        now: datetime | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        entry = {
            "at": to_iso(now or utcnow()),
            "kind": str(kind or "idea")[:20],
            "text": str(text or "")[:1000],
            "post_id": str(post_id or "")[:80],
            "language": str(language or "fa")[:4],
            "status": str(status or "")[:30],
        }
        rows = self.data.setdefault("owner_inputs", [])
        if not isinstance(rows, list):
            rows = []
            self.data["owner_inputs"] = rows
        rows.append(entry)
        self.data["owner_inputs"] = rows[-max(1, int(limit)):]
        return entry

    def proposed_angles(self) -> list[dict[str, Any]]:
        rows = self.data.get("proposed_angles")
        return [item for item in rows if isinstance(item, dict)] if isinstance(rows, list) else []

    def add_proposed_angles(self, entries: Iterable[dict[str, Any]], *, limit: int = 30) -> list[dict[str, Any]]:
        rows = self.proposed_angles()
        seen = {str(item.get("id") or "") for item in rows}
        seen_sources = {str(item.get("source_url") or "") for item in rows if item.get("source_url")}
        added: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            angle_id = str(entry.get("id") or "").strip()
            source_url = str(entry.get("source_url") or "").strip()
            if not angle_id or angle_id in seen or (source_url and source_url in seen_sources):
                continue
            clean = dict(entry)
            clean["id"] = angle_id
            rows.append(clean)
            seen.add(angle_id)
            if source_url:
                seen_sources.add(source_url)
            added.append(clean)
        if len(rows) > max(1, int(limit)):
            rows = rows[-max(1, int(limit)):]
        self.data["proposed_angles"] = rows
        return added

    # -- housekeeping -----------------------------------------------------
    def prune(self, now: datetime | None = None, *, seen_days: int = 45, quota_days: int = 7, daily_days: int = 60) -> None:
        now = ensure_aware(now or utcnow())
        today = now.date()

        seen = self.data.get("seen", {})
        for key in list(seen):
            parsed = parse_iso(seen[key])
            if not parsed or (now - parsed) > timedelta(days=seen_days):
                seen.pop(key, None)

        cache = self.data.get("llm_cache", {})
        for key in list(cache):
            entry = cache[key]
            created = parse_iso(entry.get("created_at")) if isinstance(entry, dict) else None
            if not created or (now - created) > timedelta(days=30):
                cache.pop(key, None)

        for store, keep_days in ((self.data.get("quota", {}), quota_days), (self.data.get("daily", {}), daily_days), (self.data.get("variety_log", {}), daily_days)):
            if not isinstance(store, dict):
                continue
            cutoff = (today - timedelta(days=keep_days)).isoformat()
            for day in list(store):
                if str(day) < cutoff:
                    store.pop(day, None)

        for key_name, keep_days in (("entity_cooldowns", 75), ("angle_usage", 120)):
            bucket = self.data.get(key_name)
            if not isinstance(bucket, dict):
                continue
            for key in list(bucket):
                try:
                    used = date.fromisoformat(str(bucket[key])[:10])
                except ValueError:
                    bucket.pop(key, None)
                    continue
                if (today - used).days > keep_days:
                    bucket.pop(key, None)

        for key_name, limit in (("platform_events", 100), ("llm_events", 50), ("dashboard_command_log", 50), ("published_history", 200), ("owner_inputs", 50), ("proposed_angles", 30)):
            bucket = self.data.get(key_name)
            if isinstance(bucket, list) and len(bucket) > limit:
                self.data[key_name] = bucket[-limit:]
