"""Part 2 slot planner tests (Tehran local windows, gaps, lead time, seeded jitter)."""

from __future__ import annotations

import random
import tempfile
import unittest
from datetime import date, datetime, timezone
from unittest import mock

from bot.errors import ConfigError
from bot.models import Post, Variant
from bot.planner import _intervals_for_day, _local_window_intervals, existing_slots, next_slot, plan_slots, record_plan
from bot.queue import QueueStore
from bot.state import StateStore
from bot.utils import parse_iso, to_iso

from tests.helpers import NOW, TempProject, both_platforms, make_post

UTC = timezone.utc


def utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def planner_project(tmp: str, *, extra: dict | None = None, platforms: dict | None = None) -> TempProject:
    data = {
        "schedule": {
            "default_jitter_minutes": 0,
            "min_gap_minutes": 45,
        },
        "writer": {
            "lead_minutes": 15,
            "slot_round_minutes": 5,
        },
    }
    if extra:
        for key, value in extra.items():
            if isinstance(value, dict) and isinstance(data.get(key), dict):
                data[key] = {**data[key], **value}
            else:
                data[key] = value
    return TempProject(tmp, extra=data, platforms=platforms)


class PlannerTests(unittest.TestCase):
    def test_slot_within_tehran_window_with_lead_and_rounding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = planner_project(tmp)
            cfg = project.cfg
            # 09:30 Tehran == 06:00 UTC; lead 15 -> 09:45 Tehran == 06:15 UTC.
            stamp = next_slot(cfg, "telegram", now=utc(2026, 12, 17, 6, 0))
            self.assertEqual(stamp, utc(2026, 12, 17, 6, 15))
            # 06:03 UTC == 09:33 Tehran; earliest 09:48 rounds up to 09:50 == 06:20 UTC.
            stamp2 = next_slot(cfg, "telegram", now=utc(2026, 12, 17, 6, 3))
            self.assertEqual(stamp2, utc(2026, 12, 17, 6, 20))
            # Output is serializable UTC ISO.
            self.assertEqual(to_iso(stamp), "2026-12-17T06:15:00+00:00")

    def test_before_window_start_uses_window_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = planner_project(tmp)
            # 03:30 UTC == 07:00 Tehran; lead 15 -> 07:15, before 08:00 window start.
            stamp = next_slot(project.cfg, "telegram", now=utc(2026, 12, 17, 3, 30))
            self.assertEqual(stamp, utc(2026, 12, 17, 4, 30))  # 08:00 Tehran

    def test_after_window_end_rolls_to_next_day(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = planner_project(tmp)
            # 20:30 UTC == 00:00 next day Tehran (past 23:00 window).
            stamp = next_slot(project.cfg, "telegram", now=utc(2026, 12, 17, 20, 30))
            self.assertEqual(stamp, utc(2026, 12, 18, 4, 30))  # 08:00 Tehran on the 18th

    def test_existing_slots_respect_min_gap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = planner_project(tmp)
            queue = QueueStore.load(project.cfg.path("queue"))
            queue.add(make_post("p_existing", scheduled_at=to_iso(utc(2026, 12, 17, 6, 30)), now=NOW))
            self.assertEqual(existing_slots(queue, "telegram"), [utc(2026, 12, 17, 6, 30)])
            # Earliest 09:45 Tehran is only 15 min from 10:00 -> must move to 10:50 Tehran.
            stamp = next_slot(project.cfg, "telegram", queue, now=utc(2026, 12, 17, 6, 0))
            self.assertEqual(stamp, utc(2026, 12, 17, 7, 20))
            self.assertGreaterEqual((stamp - utc(2026, 12, 17, 7, 20)).total_seconds(), -1)
            self.assertGreaterEqual(abs((stamp - utc(2026, 12, 17, 6, 30)).total_seconds()), 45 * 60)

    def test_non_live_variants_do_not_block_slots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = planner_project(tmp)
            queue = QueueStore.load(project.cfg.path("queue"))
            post = Post(id="p_published", title="x", body_blocks=[{"kind": "paragraph", "text": "x"}])
            post.variants["telegram"] = Variant(platform="telegram", status="published", scheduled_at=to_iso(utc(2026, 12, 17, 6, 30)))
            queue.add(post)
            self.assertEqual(existing_slots(queue, "telegram"), [])
            stamp = next_slot(project.cfg, "telegram", queue, now=utc(2026, 12, 17, 6, 0))
            self.assertEqual(stamp, utc(2026, 12, 17, 6, 15))

    def test_window_days_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = planner_project(tmp, extra={"schedule": {"windows": {"telegram": {"start": "08:00", "end": "09:00", "days": ["sat"], "jitter_minutes": 0}}}})
            cfg = project.cfg
            self.assertEqual(_intervals_for_day(cfg, "telegram", date(2026, 12, 18)), [])  # Friday
            intervals = _intervals_for_day(cfg, "telegram", date(2026, 12, 19))  # Saturday
            self.assertEqual(len(intervals), 1)
            start_local, end_local = intervals[0]
            self.assertEqual((start_local.hour, start_local.minute), (8, 0))
            self.assertEqual((end_local.hour, end_local.minute), (9, 0))
            # Thursday 09:30 Tehran -> next allowed Saturday 08:00 Tehran (04:30 UTC).
            stamp = next_slot(cfg, "telegram", now=utc(2026, 12, 17, 6, 0))
            self.assertEqual(stamp, utc(2026, 12, 19, 4, 30))
            all_intervals = _local_window_intervals(cfg, "telegram", utc(2026, 12, 17, 6, 0))
            self.assertGreaterEqual(len(all_intervals), 2)

    def test_seeded_jitter_is_bounded_and_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = planner_project(tmp, extra={"schedule": {"default_jitter_minutes": 6}})
            cfg = project.cfg
            now = utc(2026, 12, 17, 3, 30)  # 07:00 Tehran, before window
            first = next_slot(cfg, "telegram", now=now, rng=random.Random(42))
            second = next_slot(cfg, "telegram", now=now, rng=random.Random(42))
            self.assertEqual(first, second)
            self.assertGreaterEqual(first, utc(2026, 12, 17, 4, 30))  # never before 08:00 Tehran
            self.assertLessEqual(first, utc(2026, 12, 17, 4, 36))
            self.assertEqual(first.second, 0)
            self.assertEqual(first.microsecond, 0)

            # Window-level jitter override.
            project2 = planner_project(tmp + "_2", extra={"schedule": {"default_jitter_minutes": 6, "windows": {"telegram": {"start": "08:00", "end": "23:00", "jitter_minutes": 0}}}})
            exact = next_slot(project2.cfg, "telegram", now=now, rng=random.Random(42))
            self.assertEqual(exact, utc(2026, 12, 17, 4, 30))

    def test_plan_slots_per_platform_and_existing_busy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = planner_project(
                tmp,
                platforms=both_platforms(),
                extra={"schedule": {"windows": {
                    "telegram": {"start": "08:00", "end": "23:00"},
                    "bale": {"start": "10:00", "end": "12:00"},
                }}},
            )
            cfg = project.cfg
            queue = QueueStore.load(cfg.path("queue"))
            post = Post(id="p_plan", title="x", body_blocks=[{"kind": "paragraph", "text": "x"}])
            slots = plan_slots(cfg, post, queue, now=utc(2026, 12, 17, 6, 0))
            self.assertEqual(set(slots), {"telegram", "bale"})
            self.assertEqual(parse_iso(slots["telegram"]), utc(2026, 12, 17, 6, 15))  # 09:45 Tehran
            self.assertEqual(parse_iso(slots["bale"]), utc(2026, 12, 17, 6, 30))  # 10:00 Tehran

            # Once the first planned post is in the queue, the second avoids its slot.
            post.variants["telegram"] = Variant(platform="telegram", status="queued", scheduled_at=slots["telegram"])
            queue.add(post)
            post2 = Post(id="p_plan_2", title="y", body_blocks=[{"kind": "paragraph", "text": "y"}])
            slots2 = plan_slots(cfg, post2, queue, now=utc(2026, 12, 17, 6, 0))
            first_tg = parse_iso(slots["telegram"])
            second_tg = parse_iso(slots2["telegram"])
            self.assertNotEqual(first_tg, second_tg)
            self.assertGreaterEqual(abs((second_tg - first_tg).total_seconds()), 45 * 60)
            self.assertEqual(parse_iso(slots2["bale"]), parse_iso(slots["bale"]))

            # Deterministic without explicit rng (seeded from day/post/platform).
            self.assertEqual(plan_slots(cfg, post, queue, now=utc(2026, 12, 17, 6, 0)), plan_slots(cfg, post, queue, now=utc(2026, 12, 17, 6, 0)))

    def test_no_free_slot_raises_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = planner_project(tmp)
            with mock.patch("bot.planner._local_window_intervals", return_value=[]):
                with self.assertRaises(ConfigError):
                    next_slot(project.cfg, "telegram", now=utc(2026, 12, 17, 6, 0))

    def test_record_plan_keeps_recent_days(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = planner_project(tmp)
            state = StateStore.load(project.cfg.path("state"))
            for index in range(1, 10):
                day = f"2026-12-{index:02d}"
                entry = record_plan(
                    state, day, post_id=f"p_{index}", language="fa", angle="angle", title="عنوان",
                    slots={"telegram": "2026-12-19T04:30:00+00:00"}, score=8.5, now=NOW, keep_days=7,
                )
                self.assertEqual(entry["post_id"], f"p_{index}")
                self.assertEqual(entry["score"], 8.5)
            plan = state.data["plan"]
            self.assertEqual(len(plan), 7)
            self.assertNotIn("2026-12-01", plan)
            self.assertNotIn("2026-12-02", plan)
            self.assertIn("2026-12-09", plan)
            self.assertEqual(plan["2026-12-09"]["posts"][0]["platforms"], {"telegram": "2026-12-19T04:30:00+00:00"})
            self.assertIn("generated_at", plan["2026-12-09"])


if __name__ == "__main__":
    unittest.main()
