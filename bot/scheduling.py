"""Timezone / time-window helpers (all stored times are UTC, displayed Tehran).

The editorial planner (Part 2) builds on these helpers to assign each variant
to a per-platform local window with a little jitter, so posting times do not
look mechanical.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta
from typing import Any

from bot.config import Config
from bot.utils import ensure_aware, parse_iso, to_iso, utcnow


def to_local(cfg: Config, when: Any = None) -> datetime:
    stamp = parse_iso(when) or utcnow()
    return ensure_aware(stamp).astimezone(cfg.tz)


def format_local(cfg: Config, when: Any, fmt: str = "%Y-%m-%d %H:%M") -> str:
    stamp = parse_iso(when)
    if stamp is None:
        return "—"
    return stamp.astimezone(cfg.tz).strftime(fmt)


def format_local_time(cfg: Config, when: Any) -> str:
    return format_local(cfg, when, "%H:%M")


def format_local_short(cfg: Config, when: Any) -> str:
    return format_local(cfg, when, "%m-%d %H:%M")


def parse_local_datetime(cfg: Config, text: str) -> datetime | None:
    """Parse a reschedule time entered by the admin.

    Accepted:
      * "2026-12-18 18:30" or "2026-12-18T18:30" -> Tehran local time
      * full ISO with offset / Z, e.g. "2026-12-18T15:00:00Z" -> exact UTC
    Returns an aware UTC datetime or None.
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    candidate = raw.replace("Z", "+00:00")
    # A timezone-aware ISO timestamp keeps its own offset.
    try:
        parsed = datetime.fromisoformat(candidate)
        if parsed.tzinfo is not None:
            return ensure_aware(parsed)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            naive = datetime.strptime(raw, fmt)
            return ensure_aware(naive.replace(tzinfo=cfg.tz))
        except ValueError:
            continue
    return None


def _minutes_of_day(hhmm: str) -> int | None:
    try:
        hours, minutes = str(hhmm).strip().split(":")[:2]
        value = int(hours) * 60 + int(minutes)
    except (ValueError, AttributeError):
        return None
    if 0 <= value < 24 * 60:
        return value
    return None


def in_time_window(local_dt: datetime, start: str, end: str) -> bool:
    """True when local_dt's time of day lies inside [start, end].

    Windows wrapping midnight (e.g. 22:00 -> 02:00) are supported.
    """
    start_min = _minutes_of_day(start)
    end_min = _minutes_of_day(end)
    if start_min is None or end_min is None:
        return True
    current = local_dt.hour * 60 + local_dt.minute
    if start_min <= end_min:
        return start_min <= current <= end_min
    return current >= start_min or current <= end_min


def window_for(cfg: Config, platform: str) -> dict[str, Any]:
    raw = cfg.get(f"schedule.windows.{platform}", {})
    return raw if isinstance(raw, dict) else {}


def platform_window_allows(cfg: Config, platform: str, when: Any) -> bool:
    window = window_for(cfg, platform)
    if not window:
        return True
    local_dt = to_local(cfg, when)
    days = window.get("days")
    if isinstance(days, list) and days:
        weekday = local_dt.strftime("%a").lower()
        if weekday not in {str(day).lower() for day in days}:
            return False
    return in_time_window(local_dt, str(window.get("start") or "00:00"), str(window.get("end") or "23:59"))


def apply_jitter(dt: datetime, jitter_minutes: float, rng: random.Random | None = None) -> datetime:
    """Move dt by a random symmetric jitter (deterministic with a seeded rng)."""
    jitter = max(0.0, float(jitter_minutes))
    if jitter <= 0:
        return ensure_aware(dt)
    generator = rng or random.Random()
    offset = generator.uniform(-jitter, jitter)
    return ensure_aware(dt) + timedelta(minutes=offset)


def iso_in_minutes(minutes: float, now: datetime | None = None) -> str:
    return to_iso(ensure_aware(now or utcnow()) + timedelta(minutes=float(minutes)))
