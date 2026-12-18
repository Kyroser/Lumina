"""Slot planner: assign new posts to per-platform local windows.

All configured windows use Tehran local time. A slot:

  * falls inside ``schedule.windows.<platform>`` (start/end, optional days),
  * is at least ``schedule.min_gap_minutes`` away from existing live variants
    on that platform,
  * starts no earlier than now + ``writer.lead_minutes``,
  * is rounded up to ``writer.slot_round_minutes`` and receives small random
    jitter (``schedule.default_jitter_minutes``) so posting times look human.

The planner never mutates state or queue; callers attach the returned ISO
timestamps to variants. RNG is seeded from the post id + day unless passed.
"""

from __future__ import annotations

import random
from datetime import date, datetime, time, timedelta
from typing import Any, Iterable

from bot.config import Config
from bot.models import Post
from bot.queue import QueueStore
from bot.scheduling import apply_jitter, in_time_window, window_for
from bot.utils import ensure_aware, parse_iso, stable_hash, to_iso, utcnow


def _hhmm(text: Any, fallback: str) -> tuple[int, int]:
    raw = str(text or fallback).strip()
    try:
        hours, minutes = raw.split(":", 1)[:2]
        h, m = int(hours), int(minutes)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except (ValueError, AttributeError):
        pass
    h, m = fallback.split(":", 1)
    return int(h), int(m)


def _round_up_epoch(stamp: datetime, step_minutes: int) -> datetime:
    step = max(1, int(step_minutes)) * 60
    epoch = int(ensure_aware(stamp).timestamp())
    rounded = ((epoch + step - 1) // step) * step
    return datetime.fromtimestamp(rounded, tz=ensure_aware(stamp).tzinfo)


def _intervals_for_day(cfg: Config, platform: str, day: date) -> list[tuple[datetime, datetime]]:
    window = window_for(cfg, platform)
    if not window:
        start_t, end_t = time(0, 0), time(23, 59)
    else:
        sh, sm = _hhmm(window.get("start"), "00:00")
        eh, em = _hhmm(window.get("end"), "23:59")
        start_t, end_t = time(sh, sm), time(eh, em)
        days = window.get("days")
        if isinstance(days, list) and days:
            weekday = day.strftime("%a").lower()
            if weekday not in {str(item).lower() for item in days}:
                return []
    tz = cfg.tz
    start_local = datetime.combine(day, start_t, tzinfo=tz)
    end_local = datetime.combine(day, end_t, tzinfo=tz)
    if end_local <= start_local:
        end_local += timedelta(days=1)
    return [(start_local, end_local)]


def _local_window_intervals(cfg: Config, platform: str, earliest_utc: datetime, horizon_days: int = 14) -> list[tuple[datetime, datetime]]:
    """Return (start_utc, end_utc) intervals that overlap [earliest, ...]."""
    tz = cfg.tz
    local_day = earliest_utc.astimezone(tz).date()
    intervals: list[tuple[datetime, datetime]] = []
    for offset in range(-1, horizon_days + 1):
        day = local_day + timedelta(days=offset)
        for start_local, end_local in _intervals_for_day(cfg, platform, day):
            utc = ensure_aware(earliest_utc).tzinfo
            start_utc, end_utc = start_local.astimezone(utc), end_local.astimezone(utc)
            if end_utc > earliest_utc:
                intervals.append((start_utc, end_utc))
    intervals.sort(key=lambda pair: pair[0])
    return intervals


def existing_slots(queue: QueueStore | None, platform: str) -> list[datetime]:
    slots: list[datetime] = []
    if queue is None:
        return slots
    for post in queue.posts:
        variant = post.variants.get(platform)
        if variant is None or not variant.is_live:
            continue
        stamp = parse_iso(variant.scheduled_at)
        if stamp is not None:
            slots.append(ensure_aware(stamp))
    return sorted(slots)


def next_slot(
    cfg: Config,
    platform: str,
    queue: QueueStore | None = None,
    *,
    now: datetime | None = None,
    rng: random.Random | None = None,
    existing: Iterable[datetime] | None = None,
) -> datetime:
    """Find the next free UTC slot for one platform."""
    now = ensure_aware(now or utcnow())
    lead_minutes = max(0, cfg.get_int("writer.lead_minutes", 15))
    earliest = now + timedelta(minutes=lead_minutes)
    gap_minutes = max(1, cfg.get_int("schedule.min_gap_minutes", 45))
    gap = timedelta(minutes=gap_minutes)
    round_step = max(1, cfg.get_int("writer.slot_round_minutes", 5))
    window = window_for(cfg, platform)
    jitter_minutes = max(0.0, cfg.get_float("schedule.default_jitter_minutes", 6))
    if window.get("jitter_minutes") is not None:
        try:
            jitter_minutes = max(0.0, float(window.get("jitter_minutes")))
        except (TypeError, ValueError):
            pass
    busy = list(existing) if existing is not None else existing_slots(queue, platform)
    busy = [ensure_aware(item) for item in busy]

    intervals = _local_window_intervals(cfg, platform, earliest)
    for win_start, win_end in intervals:
        cursor = max(win_start, earliest)
        # Rounding and jitter need some room before the interval closes.
        if cursor + timedelta(minutes=1) > win_end:
            continue
        for _ in range(2000):
            base = _round_up_epoch(cursor, round_step)
            if base >= win_end:
                break
            jittered = apply_jitter(base, jitter_minutes, rng)
            jittered = max(jittered, earliest, win_start)
            if jittered >= win_end:
                jittered = min(base, win_end - timedelta(minutes=1))
            # Round jitter to whole minutes for readable schedules.
            jittered = jittered.replace(second=0, microsecond=0)
            if jittered < earliest or jittered < win_start:
                jittered = _round_up_epoch(max(earliest, win_start), round_step)
            # Make sure the jittered slot still satisfies the local window.
            local_check = jittered.astimezone(cfg.tz)
            if jittered >= win_end or not in_time_window(local_check, str(window.get("start") or "00:00"), str(window.get("end") or "23:59")):
                cursor = base + timedelta(minutes=round_step)
                continue
            conflict = next((stamp for stamp in busy if abs((stamp - jittered).total_seconds()) < gap.total_seconds()), None)
            if conflict is None:
                # Also ensure the base itself is not too close (jitter could hide a conflict).
                base_conflict = next((stamp for stamp in busy if abs((stamp - base).total_seconds()) < gap.total_seconds()), None)
                if base_conflict is None:
                    return jittered
                cursor = max(base + timedelta(minutes=round_step), base_conflict + gap + timedelta(minutes=1))
            else:
                cursor = max(base + timedelta(minutes=round_step), conflict + gap + timedelta(minutes=1))
    from bot.errors import ConfigError

    raise ConfigError(f"no free schedule slot found for platform '{platform}' in the configured windows")


def plan_slots(
    cfg: Config,
    post: Post,
    queue: QueueStore | None,
    *,
    now: datetime | None = None,
    rng: random.Random | None = None,
    platforms: Iterable[str] | None = None,
) -> dict[str, str]:
    """Plan one UTC ISO slot per target platform for a post."""
    now = ensure_aware(now or utcnow())
    day = cfg.local_day(now)
    targets = [str(name) for name in (platforms if platforms is not None else cfg.enabled_platforms())]
    result: dict[str, str] = {}
    planned_this_run: dict[str, list[datetime]] = {}
    for platform in targets:
        generator = rng if rng is not None else random.Random(stable_hash("slot", day, post.id, platform))
        extra = planned_this_run.setdefault(platform, [])
        slot = next_slot(cfg, platform, queue, now=now, rng=generator, existing=existing_slots(queue, platform) + extra)
        extra.append(slot)
        result[platform] = to_iso(slot)
    return result


def record_plan(state: Any, day: str, *, post_id: str, language: str, angle: str, title: str, slots: dict[str, str], score: float | None = None, now: datetime | None = None, keep_days: int = 7) -> dict[str, Any]:
    """Append a generated post's slots to state['plan'][day] (kept 7 days)."""
    plan = state.data.setdefault("plan", {})
    bucket = plan.setdefault(str(day), {"generated_at": to_iso(now or utcnow()), "posts": []})
    bucket["generated_at"] = to_iso(now or utcnow())
    posts = bucket.setdefault("posts", [])
    if not isinstance(posts, list):
        posts = []
        bucket["posts"] = posts
    entry: dict[str, Any] = {
        "post_id": post_id,
        "language": language,
        "angle": angle,
        "title": title[:140],
        "platforms": dict(slots),
    }
    if score is not None:
        entry["score"] = float(score)
    posts.append(entry)
    for old in sorted(plan)[:-max(1, int(keep_days))]:
        plan.pop(old, None)
    return entry
