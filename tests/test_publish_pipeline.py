"""Publishing pipeline tests: scheduling, retries, isolation, geo fallback, caps, admin pause."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from bot.errors import AuthError, FormatError, GeoBlockedError, TransientError
from bot.models import Post
from bot.platforms.assisted import load_packs
from bot.platforms.base import SendResult
from bot.publish import PublishSummary, run_publish
from bot.queue import QueueStore
from bot.state import StateStore
from bot.utils import to_iso

from tests.helpers import NOW, FakeClient, FakePublisher, TempProject, admin_update, both_platforms, make_post


def _setup(tmp: str, *, extra=None, platforms=None, posts=()):
    project = TempProject(
        tmp,
        platforms=platforms or both_platforms(),
        extra={"content": {"approval": {"mode": "off"}}, **(extra or {})},
    )
    state = StateStore.load(project.cfg.path("state"))
    queue = QueueStore.load(project.cfg.path("queue"))
    for post in posts:
        queue.add(post)
    state.save()
    queue.save()
    return project, project.cfg, state, queue


def _publishers(*names: str, tg_results=None, bale_results=None, tg_health=None, bale_health=None):
    result = {}
    if "telegram" in names:
        result["telegram"] = FakePublisher("telegram", send_results=tg_results, health=tg_health)
    if "bale" in names:
        result["bale"] = FakePublisher("bale", send_results=bale_results, health=bale_health)
    return result


def _run(cfg, pubs, *, now=NOW, admin=None, poll_admin=False, **kwargs):
    return run_publish(
        cfg,
        publishers=pubs,
        admin_client=admin if admin is not None else FakeClient(),
        poll_admin=poll_admin,
        healthcheck=kwargs.pop("healthcheck", False),
        now=now,
        **kwargs,
    )


class BasicPipelineTests(unittest.TestCase):
    def test_publish_both_platforms_persists_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_both_1", platforms=("telegram", "bale"))
            _, cfg, state, queue = _setup(tmp, posts=[post])
            pubs = _publishers("telegram", "bale")
            summary = _run(cfg, pubs)
            self.assertEqual(summary.counts()["published"], 2)
            self.assertEqual(len(summary.published), 2)
            self.assertEqual({row["platform"] for row in summary.published}, {"telegram", "bale"})
            self.assertTrue(any("[published]" in line for line in summary.lines()))
            summary_dict = summary.as_dict()
            self.assertTrue(summary_dict["published"])

            reloaded_q = QueueStore.load(cfg.path("queue"))
            saved = reloaded_q.find("p_both_1")
            self.assertEqual(saved.variants["telegram"].status, "published")
            self.assertEqual(saved.variants["bale"].status, "published")
            self.assertEqual(saved.variants["telegram"].external_id, "ext_1")
            self.assertEqual(saved.variants["telegram"].published_at, to_iso(NOW))

            reloaded_s = StateStore.load(cfg.path("state"))
            self.assertEqual(reloaded_s.data["last_publish_at"], to_iso(NOW))
            history = reloaded_s.data["published_history"]
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["platforms"], ["telegram", "bale"])
            self.assertEqual(history[0]["id"], "p_both_1")
            day = cfg.local_day(NOW)
            self.assertEqual(reloaded_s.daily_counts(day)["published"], {"telegram": 1, "bale": 1})
            self.assertEqual(reloaded_s.data["stats"]["published"], 2)
            self.assertIsNotNone(reloaded_s.data["first_run_at"])

    def test_future_not_due_and_awaiting_requires_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            future = make_post("p_future", scheduled_at=to_iso(NOW + timedelta(hours=1)))
            waiting = make_post("p_wait", status="awaiting_approval", scheduled_at=to_iso(NOW - timedelta(hours=1)))
            _, cfg, state, queue = _setup(tmp, posts=[future, waiting])
            pubs = _publishers("telegram")
            summary = _run(cfg, pubs)
            self.assertEqual(summary.counts()["published"], 0)
            self.assertEqual(pubs["telegram"].sent, [])

            queue.approve("p_wait", "telegram", by="admin", now=NOW)
            queue.save()
            summary = _run(cfg, pubs, now=NOW + timedelta(minutes=5))
            self.assertEqual(summary.counts()["published"], 1)
            self.assertEqual(pubs["telegram"].sent, [("p_wait", "telegram")])

    def test_global_and_platform_pause(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_pause_1", platforms=("telegram", "bale"))
            _, cfg, state, queue = _setup(tmp, posts=[post])
            state.set_paused(True, now=NOW)
            state.set_paused(True, "bale", now=NOW)
            state.save()
            pubs = _publishers("telegram", "bale")
            summary = _run(cfg, pubs)
            self.assertTrue(summary.paused)
            self.assertEqual(pubs["telegram"].sent, [])
            self.assertEqual(pubs["bale"].sent, [])
            # Nothing persisted as published; last_publish_at still updated on a real (paused) run
            reloaded = QueueStore.load(cfg.path("queue"))
            self.assertEqual(reloaded.find("p_pause_1").variants["telegram"].status, "queued")

            state = StateStore.load(cfg.path("state"))
            state.set_paused(False, now=NOW)
            state.save()
            summary = _run(cfg, pubs)
            self.assertFalse(summary.paused)
            self.assertEqual(pubs["telegram"].sent, [("p_pause_1", "telegram")])
            self.assertEqual(pubs["bale"].sent, [])

    def test_dry_run_plans_without_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_dry_1", platforms=("telegram", "bale"))
            project, cfg, state, queue = _setup(tmp, posts=[post])
            state_before = cfg.path("state").read_text(encoding="utf-8")
            queue_before = cfg.path("queue").read_text(encoding="utf-8")
            pubs = _publishers("telegram", "bale")
            admin = FakeClient()
            summary = _run(cfg, pubs, dry_run=True, admin=admin)
            self.assertTrue(summary.dry_run)
            self.assertEqual(summary.counts()["planned"], 2)
            self.assertEqual(summary.counts()["published"], 0)
            self.assertTrue(any("[dry-run]" in line for line in summary.lines()))
            # publish() is still called on the publisher, which handles dry_run internally;
            # no admin notifications or state changes happen.
            self.assertEqual(admin.payloads("sendMessage"), [])
            self.assertEqual(cfg.path("state").read_text(encoding="utf-8"), state_before)
            self.assertEqual(cfg.path("queue").read_text(encoding="utf-8"), queue_before)
            self.assertEqual(list(cfg.path("assisted_dir").glob("*.json")), [])

    def test_unknown_or_disabled_platform_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_sel_1", platforms=("telegram", "bale"))
            _, cfg, _, _ = _setup(tmp, posts=[post])
            pubs = _publishers("telegram", "bale")
            summary = _run(cfg, pubs, platform="myspace")
            self.assertTrue(summary.errors)
            self.assertEqual(pubs["telegram"].sent, [])
            summary = _run(cfg, pubs, platform="telegram")
            self.assertEqual(pubs["telegram"].sent, [("p_sel_1", "telegram")])
            self.assertEqual(pubs["bale"].sent, [])


class FailureHandlingTests(unittest.TestCase):
    def test_transient_retry_backoff_then_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_retry_1", platforms=("telegram",))
            _, cfg, state, _ = _setup(tmp, posts=[post], extra={"limits": {"max_send_attempts": 3, "retry_base_minutes": 10, "retry_max_minutes": 30}})
            pubs = _publishers("telegram", tg_results=[TransientError("timeout")])
            summary = _run(cfg, pubs)
            self.assertEqual(summary.counts()["retried"], 1)
            self.assertEqual(summary.counts()["failed"], 0)
            saved = QueueStore.load(cfg.path("queue")).find("p_retry_1")
            variant = saved.variants["telegram"]
            self.assertEqual(variant.status, "queued")
            self.assertEqual(variant.attempts, 1)
            self.assertEqual(variant.next_attempt_at, to_iso(NOW + timedelta(minutes=10)))
            self.assertEqual(variant.last_error[:7], "timeout")

            # Before next_attempt_at: not due.
            summary2 = _run(cfg, pubs, now=NOW + timedelta(minutes=5))
            self.assertEqual(summary2.counts()["retried"] + summary2.counts()["published"], 0)
            self.assertEqual(len(pubs["telegram"].sent), 1)

            # After next_attempt_at: succeeds.
            summary3 = _run(cfg, pubs, now=NOW + timedelta(minutes=11))
            self.assertEqual(summary3.counts()["published"], 1)
            saved = QueueStore.load(cfg.path("queue")).find("p_retry_1")
            self.assertEqual(saved.variants["telegram"].status, "published")

    def test_transient_exhausts_to_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_fail_1", platforms=("telegram",))
            _, cfg, _, _ = _setup(tmp, posts=[post], extra={"limits": {"max_send_attempts": 2, "retry_base_minutes": 10}})
            pubs = _publishers("telegram", tg_results=[TransientError("down"), TransientError("still down")])
            summary = _run(cfg, pubs)
            self.assertEqual(summary.counts()["retried"], 1)
            # second attempt run 11 minutes later
            summary2 = _run(cfg, pubs, now=NOW + timedelta(minutes=11))
            self.assertEqual(summary2.counts()["failed"], 1)
            saved = QueueStore.load(cfg.path("queue")).find("p_fail_1")
            self.assertEqual(saved.variants["telegram"].status, "failed")
            self.assertIsNone(saved.variants["telegram"].next_attempt_at)
            reloaded_state = StateStore.load(cfg.path("state"))
            self.assertEqual(reloaded_state.daily_counts(cfg.local_day(NOW + timedelta(minutes=11)))["failed"], {"telegram": 1})

    def test_format_error_isolated_between_platforms_and_posts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p1 = make_post("p_iso_1", platforms=("telegram", "bale"), scheduled_at=to_iso(NOW - timedelta(minutes=10)))
            p2 = make_post("p_iso_2", platforms=("bale",), scheduled_at=to_iso(NOW - timedelta(minutes=5)))
            _, cfg, _, _ = _setup(tmp, posts=[p1, p2])
            pubs = _publishers(
                "telegram", "bale",
                bale_results=[FormatError("bad html"), SendResult(ok=True, external_id="ext_2", message="ok", meta={})],
            )
            summary = _run(cfg, pubs)
            self.assertEqual(summary.counts()["published"], 2)  # telegram p1 + bale p2
            self.assertEqual(summary.counts()["failed"], 1)     # bale p1
            self.assertEqual(pubs["telegram"].sent, [("p_iso_1", "telegram")])
            # both bale posts were attempted; failure on the first did not stop the second
            self.assertEqual(pubs["bale"].sent, [("p_iso_1", "bale"), ("p_iso_2", "bale")])
            q = QueueStore.load(cfg.path("queue"))
            self.assertEqual(q.find("p_iso_1").variants["bale"].status, "failed")
            self.assertEqual(q.find("p_iso_1").variants["bale"].error_kind, "format")
            self.assertEqual(q.find("p_iso_2").variants["bale"].status, "published")

    def test_auth_error_breaks_platform_but_not_others(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p1 = make_post("p_auth_1", platforms=("telegram", "bale"), scheduled_at=to_iso(NOW - timedelta(minutes=10)))
            p2 = make_post("p_auth_2", platforms=("bale",), scheduled_at=to_iso(NOW - timedelta(minutes=5)))
            _, cfg, _, _ = _setup(tmp, posts=[p1, p2])
            pubs = _publishers("telegram", "bale", bale_results=[AuthError("bad token")])
            summary = _run(cfg, pubs)
            self.assertEqual(summary.counts()["published"], 1)
            self.assertEqual(summary.counts()["failed"], 1)
            self.assertEqual(pubs["bale"].sent, [("p_auth_1", "bale")])  # p2 not attempted
            q = QueueStore.load(cfg.path("queue"))
            self.assertEqual(q.find("p_auth_2").variants["bale"].status, "queued")
            health = StateStore.load(cfg.path("state")).platform_health("bale")
            self.assertEqual(health["status"], "auth")
            self.assertFalse(health["ok"])

    def test_adapter_crash_is_contained(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_crash", platforms=("telegram", "bale"), scheduled_at=to_iso(NOW - timedelta(minutes=5)))
            _, cfg, _, _ = _setup(tmp, posts=[post])
            pubs = _publishers("telegram", "bale", bale_results=[RuntimeError("boom")])
            summary = _run(cfg, pubs)
            self.assertEqual(summary.counts()["published"], 1)
            self.assertEqual(summary.counts()["retried"], 1)
            self.assertTrue(any("adapter crash" in e for e in summary.errors))
            q = QueueStore.load(cfg.path("queue"))
            self.assertEqual(q.find("p_crash").variants["bale"].status, "queued")
            self.assertEqual(q.find("p_crash").variants["bale"].attempts, 1)


class GeoFallbackTests(unittest.TestCase):
    def test_geo_block_creates_assisted_pack_and_notifies_admin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_geo_1", platforms=("telegram", "bale"))
            _, cfg, _, _ = _setup(tmp, posts=[post])
            admin = FakeClient()
            pubs = _publishers("telegram", "bale", bale_results=[GeoBlockedError("403 from foreign IP")])
            summary = _run(cfg, pubs, admin=admin)
            self.assertEqual(summary.counts()["published"], 1)  # telegram fine
            self.assertEqual(summary.counts()["assisted"], 1)
            self.assertEqual(summary.counts()["failed"], 0)
            self.assertTrue(any("[assisted]" in line for line in summary.lines()))

            q = QueueStore.load(cfg.path("queue"))
            bale_variant = q.find("p_geo_1").variants["bale"]
            self.assertEqual(bale_variant.status, "assisted")
            self.assertEqual(bale_variant.error_kind, "geo_blocked")
            self.assertEqual(bale_variant.assisted_pack_id, "asst_bale_p_geo_1")
            packs = load_packs(cfg)
            self.assertEqual(len(packs), 1)
            self.assertEqual(packs[0]["id"], "asst_bale_p_geo_1")
            self.assertEqual(packs[0]["platform"], "bale")
            self.assertIn("متن تست", packs[0]["text"])
            self.assertTrue(packs[0]["notified"])

            sent = admin.payloads("sendMessage")
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["chat_id"], "999")
            self.assertNotIn("parse_mode", sent[0])
            self.assertIn("آماده‌ی انتشار دستی", sent[0]["text"])

            state = StateStore.load(cfg.path("state"))
            self.assertEqual(state.platform_health("bale")["status"], "geo_blocked")
            self.assertEqual(state.daily_counts(cfg.local_day(NOW))["assisted"], {"bale": 1})
            events = [e for e in state.data["platform_events"] if e["platform"] == "bale"]
            self.assertTrue(any(e["kind"] == "geo_blocked" for e in events))

    def test_marked_geo_blocked_goes_straight_to_assisted_without_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_geo_2", platforms=("bale",))
            _, cfg, state, queue = _setup(tmp, posts=[post])
            state.record_health("bale", {"ok": False, "error_kind": "geo_blocked", "message": "blocked", "latency_ms": 0}, NOW - timedelta(hours=1))
            state.save()
            pubs = _publishers("bale")
            admin = FakeClient()
            summary = _run(cfg, pubs, admin=admin)
            self.assertEqual(summary.counts()["assisted"], 1)
            self.assertEqual(pubs["bale"].sent, [])  # no network attempt
            q = QueueStore.load(cfg.path("queue"))
            self.assertEqual(q.find("p_geo_2").variants["bale"].status, "assisted")
            packs = load_packs(cfg)
            self.assertEqual(len(packs), 1)
            self.assertEqual(len(admin.payloads("sendMessage")), 1)

    def test_geo_block_dry_run_has_no_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_geo_dry", platforms=("bale",))
            _, cfg, _, _ = _setup(tmp, posts=[post])
            admin = FakeClient()
            pubs = _publishers("bale", bale_results=[GeoBlockedError("blocked")])
            summary = _run(cfg, pubs, dry_run=True, admin=admin)
            self.assertEqual(summary.counts()["assisted"], 0)
            self.assertTrue(any("geo-blocked" in e for e in summary.errors))
            self.assertEqual(load_packs(cfg), [])
            self.assertEqual(admin.payloads("sendMessage"), [])
            self.assertEqual(QueueStore.load(cfg.path("queue")).find("p_geo_dry").variants["bale"].status, "queued")

    def test_healthcheck_marks_geo_blocked_and_records_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_health_1", platforms=("telegram", "bale"))
            _, cfg, state, _ = _setup(
                tmp, posts=[post],
                extra={"geo_block": {"direct_assisted_when_marked": False}},
            )
            pubs = _publishers(
                "telegram", "bale",
                bale_health={"ok": False, "error_kind": "geo_blocked", "message": "connection blocked", "latency_ms": 3},
            )
            summary = _run(cfg, pubs, healthcheck=True)
            self.assertFalse(summary.health["bale"]["ok"])
            self.assertEqual(summary.health["bale"]["status"], "geo_blocked")
            self.assertTrue(summary.health["telegram"]["ok"])
            self.assertEqual(pubs["telegram"].health_calls, 1)
            self.assertEqual(pubs["bale"].health_calls, 1)
            self.assertEqual(summary.health["bale"]["status"], "geo_blocked")
            self.assertEqual(summary.health["bale"]["error_kind"], "geo_blocked")
            state = StateStore.load(cfg.path("state"))
            self.assertEqual(state.data["last_healthcheck_at"], to_iso(NOW))
            # With direct_assisted disabled, the send is still attempted and succeeds -> recovery
            self.assertEqual(pubs["bale"].sent, [("p_health_1", "bale")])
            self.assertEqual(len(summary.published), 2)
            state = StateStore.load(cfg.path("state"))
            self.assertTrue(state.platform_health("bale")["ok"])
            self.assertEqual(state.platform_health("bale")["status"], "ok")
            kinds = [e["kind"] for e in state.data["platform_events"] if e["platform"] == "bale"]
            self.assertIn("geo_blocked", kinds)
            self.assertIn("recovered", kinds)

            # healthcheck is not repeated within 6 hours
            post2 = make_post("p_health_2", platforms=("telegram",))
            q = QueueStore.load(cfg.path("queue"))
            q.add(post2)
            q.save()
            summary2 = _run(cfg, pubs, now=NOW + timedelta(hours=1), healthcheck=True)
            self.assertEqual(pubs["bale"].health_calls, 1)
            self.assertEqual(summary2.health, {})

    def test_healthcheck_skipped_in_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, cfg, _, _ = _setup(tmp)
            pubs = _publishers("telegram")
            summary = _run(cfg, pubs, dry_run=True, healthcheck=True)
            self.assertEqual(pubs["telegram"].health_calls, 0)
            self.assertEqual(summary.health, {})


class SchedulingAndCapTests(unittest.TestCase):
    def test_late_variant_is_expired_not_sent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_late", scheduled_at=to_iso(NOW - timedelta(hours=13)))
            _, cfg, _, _ = _setup(tmp, posts=[post])
            pubs = _publishers("telegram")
            summary = _run(cfg, pubs)
            self.assertEqual(summary.counts()["skipped"], 1)
            self.assertEqual(summary.counts()["published"], 0)
            self.assertEqual(pubs["telegram"].sent, [])
            q = QueueStore.load(cfg.path("queue"))
            self.assertEqual(q.find("p_late").variants["telegram"].status, "skipped")
            self.assertIn("expired", q.find("p_late").variants["telegram"].last_error)
            state = StateStore.load(cfg.path("state"))
            self.assertEqual(state.daily_counts(cfg.local_day(NOW))["skipped"], {"telegram": 1})

    def test_limits_total_and_per_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            posts = [make_post(f"p_limit_{i}", platforms=("telegram",), scheduled_at=to_iso(NOW - timedelta(minutes=30 - i))) for i in range(5)]
            _, cfg, _, _ = _setup(tmp, posts=posts, extra={"limits": {"max_posts_per_run": 10, "max_posts_per_platform_per_run": 2}})
            pubs = _publishers("telegram")
            summary = _run(cfg, pubs)
            self.assertEqual(summary.counts()["published"], 2)
            self.assertEqual(len(pubs["telegram"].sent), 2)

            # total limit
            q = QueueStore.load(cfg.path("queue"))
            q2 = make_post("p_limit_bale_1", platforms=("bale",))
            q3 = make_post("p_limit_tg_extra", platforms=("telegram",))
            q.add(q2)
            q.add(q3)
            q.save()
            pubs2 = _publishers("telegram", "bale")
            summary2 = _run(cfg, pubs2, limit=1)
            self.assertEqual(summary2.counts()["published"], 1)

    def test_old_terminal_posts_are_pruned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_done = make_post("p_old_done", status="published", platforms=("telegram",), published_at=to_iso(NOW - timedelta(days=30)))
            live = make_post("p_keep_live", status="queued", platforms=("telegram",), scheduled_at=to_iso(NOW + timedelta(days=2)))
            _, cfg, _, _ = _setup(tmp, posts=[old_done, live], extra={"publish": {"keep_days": 14}})
            pubs = _publishers("telegram")
            _run(cfg, pubs)
            q = QueueStore.load(cfg.path("queue"))
            self.assertIsNone(q.find("p_old_done"))
            self.assertIsNotNone(q.find("p_keep_live"))

    def test_admin_pause_command_in_same_run_prevents_publishing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_admin_pause", platforms=("telegram",))
            _, cfg, _, _ = _setup(tmp, posts=[post])
            admin = FakeClient(updates=[admin_update(21, "/pause", chat_id="999")])
            pubs = _publishers("telegram")
            summary = _run(cfg, pubs, poll_admin=True, admin=admin)
            self.assertTrue(summary.paused)
            self.assertEqual(pubs["telegram"].sent, [])
            self.assertEqual(summary.admin["handled"], 1)
            self.assertTrue(summary.admin["offset"] == 22)
            state = StateStore.load(cfg.path("state"))
            self.assertTrue(state.paused)
            self.assertEqual(state.get_admin_offset(), 22)
            # admin got the reply
            sent = admin.payloads("sendMessage")
            self.assertEqual(len(sent), 1)
            self.assertIn("متوقف", sent[0]["text"])

    def test_admin_poll_failure_does_not_break_publishing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_poll_fail", platforms=("telegram",))
            _, cfg, _, _ = _setup(tmp, posts=[post])
            admin = FakeClient(updates=TransientError("admin network down"))
            pubs = _publishers("telegram")
            summary = _run(cfg, pubs, poll_admin=True, admin=admin)
            self.assertEqual(summary.counts()["published"], 1)
            self.assertTrue(any("getUpdates failed" in e for e in summary.admin["errors"]))

    def test_admin_poll_crash_is_caught(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_poll_crash", platforms=("telegram",))
            _, cfg, _, _ = _setup(tmp, posts=[post])

            class ExplodingClient:
                def delete_webhook(self):
                    raise RuntimeError("boom")

                def get_updates(self, *args, **kwargs):
                    raise RuntimeError("boom")

            pubs = _publishers("telegram")
            summary = _run(cfg, pubs, poll_admin=True, admin=ExplodingClient())
            # deleteWebhook RuntimeError isn't a PlatformError, poll_admin_updates catches it at the pipeline level
            self.assertEqual(summary.counts()["published"], 1)
            self.assertTrue(summary.admin["errors"])


if __name__ == "__main__":
    unittest.main()
