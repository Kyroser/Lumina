"""Core tests: config, models, state/queue migrations, approvals, rendering, scheduling, tools KB."""

from __future__ import annotations

import json
import random
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from bot.approvals import approval_mode, approval_mode_summary, approval_required, initial_variant_status
from bot.config import Config, expand_env, load_config
from bot.errors import ConfigError
from bot.models import Post, Variant, effective_blocks, effective_hashtags, new_pack_id, text_to_blocks
from bot.queue import QUEUE_SCHEMA_VERSION, QueueStore, migrate_queue
from bot.rendering import render_html, render_plain, split_html
from bot.scheduling import (
    apply_jitter,
    format_local_short,
    in_time_window,
    iso_in_minutes,
    parse_local_datetime,
    platform_window_allows,
    to_local,
)
from bot.state import STATE_SCHEMA_VERSION, StateStore, migrate_state
from bot.tools_kb import ACCESS_STATUSES, ToolsKB
from bot.utils import escape_html, parse_iso, to_iso, truncate_html_visible, utcnow, visible_len

from tests.helpers import NOW, TempProject, env, make_post


class ConfigTests(unittest.TestCase):
    def test_env_expansion_and_defaults(self) -> None:
        with env(SIG="hello", CH="@mychannel"):
            self.assertEqual(expand_env("${SIG} / ${MISSING:-fallback} / ${MISSING}"), "hello / fallback / ")
            cfg = Config({"channel": {"signature": "${SIG}"}, "platforms": {"telegram": {"channel_id": "${CH}"}}}, root=Path("/tmp"))
            self.assertEqual(cfg.get("channel.signature"), "hello")
            self.assertEqual(cfg.platform_channel_id("telegram"), "@mychannel")
            self.assertEqual(cfg.get("project.name"), "Lumina")  # from DEFAULTS
            self.assertEqual(cfg.name, "Lumina")
            self.assertEqual(cfg.timezone_name, "Asia/Tehran")

    def test_typed_getters(self) -> None:
        with env():
            cfg = Config({"limits": {"max_posts_per_run": "7", "ratio": "0.5"}, "flags": {"on": "yes", "off": "0"}}, root=Path("/tmp"))
            self.assertEqual(cfg.get_int("limits.max_posts_per_run", 4), 7)
            self.assertEqual(cfg.get_int("limits.missing", 4), 4)
            self.assertEqual(cfg.get_float("limits.ratio", 0.0), 0.5)
            self.assertTrue(cfg.get_bool("flags.on"))
            self.assertFalse(cfg.get_bool("flags.off", True))

    def test_load_config_from_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(TELEGRAM_CHANNEL_ID="@filechan"):
            root = Path(tmp)
            (root / "config.yaml").write_text(
                "project:\n  name: TestLumina\nplatforms:\n  telegram:\n    enabled: true\n    channel_id: \"${TELEGRAM_CHANNEL_ID}\"\n    other: \"${NOPE:-dflt}\"\n",
                encoding="utf-8",
            )
            cfg = load_config(root=root)
            self.assertEqual(cfg.name, "TestLumina")
            self.assertEqual(cfg.platform_channel_id("telegram"), "@filechan")
            self.assertEqual(cfg.get("platforms.telegram.other"), "dflt")
            self.assertEqual(cfg.enabled_platforms(), ["telegram"])

    def test_admin_token_falls_back_to_transport_token(self) -> None:
        with env(BALE_BOT_TOKEN="bale-token"):
            cfg = Config({"admin": {"transport": "bale", "chat_id": "12345", "token_env": "ADMIN_BOT_TOKEN"}}, root=Path("/tmp"))
            self.assertEqual(cfg.admin_transport(), "bale")
            self.assertEqual(cfg.admin_chat_id(), "12345")
            self.assertEqual(cfg.admin_token(), "bale-token")
        with env(ADMIN_BOT_TOKEN="admin-token", BALE_BOT_TOKEN="bale-token"):
            cfg = Config({"admin": {"transport": "bale", "token_env": "ADMIN_BOT_TOKEN"}}, root=Path("/tmp"))
            self.assertEqual(cfg.admin_token(), "admin-token")

    def test_path_relative_to_root(self) -> None:
        with env():
            cfg = Config({}, root=Path("/tmp/xyz"))
            self.assertEqual(cfg.path("state"), Path("/tmp/xyz/data/state.json"))


class ModelTests(unittest.TestCase):
    def test_post_and_variant_roundtrip(self) -> None:
        post = make_post("p_round_1", platforms=("telegram", "bale"))
        post.variants["bale"].text = "متن بله"
        post.variants["telegram"].hashtags = []
        post.variants["telegram"].status = "published"
        data = post.to_dict()
        again = Post.from_dict(json.loads(json.dumps(data, ensure_ascii=False)))
        self.assertEqual(again.to_dict(), data)
        self.assertEqual(again.variants["bale"].text, "متن بله")
        self.assertEqual(again.variants["telegram"].hashtags, [])
        self.assertEqual(again.variants["telegram"].platform, "telegram")

    def test_live_auto_summary_helpers(self) -> None:
        post = make_post("p_live", status="queued", platforms=("telegram", "bale"))
        post.variants["bale"].status = "awaiting_approval"
        self.assertTrue(post.is_live)
        self.assertEqual(len(post.live_variants), 2)
        self.assertEqual(post.summarize_status(), "awaiting_approval")
        self.assertTrue(post.variants["bale"].is_auto)
        post.variants["bale"].status = "published"
        self.assertEqual(post.summarize_status(), "queued")
        post.variants["telegram"].status = "needs_image"
        self.assertEqual(post.summarize_status(), "needs_image")
        post.variants["telegram"].status = "assisted"
        self.assertEqual(post.summarize_status(), "assisted")
        post.variants["bale"].status = "failed"
        self.assertEqual(post.summarize_status(), "assisted")
        post.variants["telegram"].status = "skipped"
        self.assertEqual(post.summarize_status(), "failed")

    def test_effective_overrides(self) -> None:
        post = make_post("p_eff", platforms=("telegram",))
        post.title = "اصل"
        variant = post.variants["telegram"]
        self.assertEqual(effective_hashtags(post, variant), ["#تست"])
        variant.hashtags = []
        self.assertEqual(effective_hashtags(post, variant), [])
        variant.hashtags = None
        self.assertEqual(effective_hashtags(post, variant), ["#تست"])
        variant.text = "پاراگراف یک\n\nپاراگراف دو"
        blocks = effective_blocks(post, variant)
        self.assertEqual(len(blocks), 2)
        self.assertEqual(text_to_blocks("a\n\n\nb"), [{"kind": "paragraph", "text": "a"}, {"kind": "paragraph", "text": "b"}])

    def test_new_pack_id(self) -> None:
        self.assertEqual(new_pack_id("bale", "p_1"), "asst_bale_p_1")

    def test_unknown_variant_status_falls_back(self) -> None:
        variant = Variant.from_dict({"platform": "telegram", "status": "bogus"})
        self.assertEqual(variant.status, "queued")


class StateTests(unittest.TestCase):
    def test_migrate_v1_to_v3(self) -> None:
        raw = {
            "schema_version": 1,
            "created_at": "2026-01-01T00:00:00+00:00",
            "last_publish": "2026-01-02T00:00:00+00:00",
            "notes": ["یادداشت قدیمی", {"at": "2026-01-03T00:00:00+00:00", "text": "دوم", "source": "admin"}],
            "stats": {"published": 3},
            "paused": True,
            "admin_offset": 10,
        }
        migrated = migrate_state(raw)
        # input is never mutated
        self.assertEqual(raw["schema_version"], 1)
        self.assertNotIn("platform_health", raw)
        self.assertEqual(migrated["schema_version"], STATE_SCHEMA_VERSION)
        self.assertEqual(migrated["last_publish_at"], "2026-01-02T00:00:00+00:00")
        self.assertNotIn("last_publish", migrated)
        self.assertEqual(migrated["admin_last_update_at"], None)
        self.assertEqual(migrated["platform_health"], {})
        self.assertEqual(migrated["published_history"], [])
        self.assertEqual(migrated["first_run_at"], "2026-01-01T00:00:00+00:00")
        self.assertEqual(migrated["notes"][0]["text"], "یادداشت قدیمی")
        self.assertEqual(migrated["notes"][0]["source"], "legacy")
        self.assertEqual(migrated["notes"][1]["text"], "دوم")
        self.assertEqual(migrated["stats"], {"published": 3})

    def test_unknown_keys_and_future_version(self) -> None:
        migrated = migrate_state({"schema_version": 0, "custom_flag": "keep-me"})
        self.assertEqual(migrated["schema_version"], 4)
        self.assertEqual(migrated["custom_flag"], "keep-me")
        future = migrate_state({"schema_version": 99, "hello": 1})
        self.assertEqual(future["schema_version"], 99)
        self.assertEqual(future["hello"], 1)
        # StateStore preserves unknown keys too
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json", {"schema_version": 1, "custom_flag": "keep-me"})
            self.assertEqual(store.data["custom_flag"], "keep-me")
            self.assertEqual(store.data["schema_version"], STATE_SCHEMA_VERSION)

    def test_corrupt_state_file_is_backed_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("{not valid json", encoding="utf-8")
            store = StateStore.load(path)
            self.assertEqual(store.data["schema_version"], STATE_SCHEMA_VERSION)
            backup = Path(tmp) / "state.json.corrupt"
            self.assertTrue(backup.exists())
            self.assertFalse(path.exists())
            store.save()
            self.assertTrue(path.exists())
            loaded = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(loaded["schema_version"], STATE_SCHEMA_VERSION)

    def test_quota_daily_notes_pause(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            self.assertEqual(store.quota_used("gemini", "2026-12-17"), 0)
            self.assertEqual(store.quota_consume("gemini", "2026-12-17"), 1)
            self.assertEqual(store.quota_consume("gemini", "2026-12-17"), 2)
            store.quota_set("groq", "2026-12-17", 5)
            self.assertEqual(store.quota_day("2026-12-17"), {"gemini": 2, "groq": 5})

            self.assertEqual(store.bump_daily("telegram", "published", "2026-12-17"), 1)
            self.assertEqual(store.bump_daily("telegram", "published", "2026-12-17"), 2)
            self.assertEqual(store.daily_counts("2026-12-17"), {"published": {"telegram": 2}})

            for i in range(5):
                store.add_note(f"note {i}", limit=3, now=NOW)
            self.assertEqual([n["text"] for n in store.recent_notes()], ["note 2", "note 3", "note 4"])

            store.set_paused(True, now=NOW)
            self.assertTrue(store.paused)
            self.assertTrue(store.is_paused())
            self.assertTrue(store.is_paused("telegram"))
            self.assertIsNotNone(store.data["paused_at"])
            store.set_paused(False)
            self.assertFalse(store.paused)
            self.assertIsNone(store.data["paused_at"])
            store.set_paused(True, "bale")
            self.assertFalse(store.paused)
            self.assertFalse(store.is_paused("telegram"))
            self.assertTrue(store.is_paused("bale"))
            self.assertTrue(store.is_platform_paused("bale"))

    def test_record_published_history_and_cooldowns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            post = make_post("p_hist", platforms=("telegram", "bale"))
            post.angle = "Tool_Spotlight"
            store.record_published(post, "telegram", now=NOW, day="2026-12-17")
            store.record_published(post, "bale", now=NOW, day="2026-12-17")
            self.assertEqual(len(store.data["published_history"]), 1)
            entry = store.data["published_history"][0]
            self.assertEqual(entry["platforms"], ["telegram", "bale"])
            self.assertEqual(store.data["variety_log"]["2026-12-17"]["types"], {"tutorial": 1})
            today = date(2026, 12, 17)
            self.assertTrue(store.entity_used_within("chatgpt", 5, today))
            self.assertFalse(store.entity_used_within("chatgpt", 5, date(2026, 12, 25)))
            self.assertTrue(store.angle_used_within("tool_spotlight", 30, today))
            self.assertFalse(store.angle_used_within("tool_spotlight", 30, date(2027, 2, 1)))

    def test_health_events_and_misc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            self.assertFalse(store.is_geo_blocked("bale"))
            entry = store.record_health("bale", {"ok": False, "error_kind": "geo_blocked", "message": "blocked", "latency_ms": 12}, NOW)
            self.assertEqual(entry["status"], "geo_blocked")
            self.assertTrue(store.is_geo_blocked("bale"))
            ok_back = store.record_health("bale", {"ok": True, "message": "ok"}, NOW)
            self.assertEqual(ok_back["status"], "ok")
            self.assertEqual(store.platform_health("bale")["last_ok_at"], to_iso(NOW))

            store.set_admin_offset(42, now=NOW)
            self.assertEqual(store.get_admin_offset(), 42)
            store.record_command("cmd_1", "note", True, "done", now=NOW)
            self.assertEqual(store.data["dashboard_command_log"][0]["action"], "note")
            store.record_growth("2026-12-17", "telegram", 100)
            self.assertEqual(store.data["growth"]["2026-12-17"]["telegram"], 100)
            summary = store.record_sources_day("2026-12-17", [
                {"source": "hn", "status": "ok", "items": 5},
                {"source": "zoom", "status": "blocked", "items": 0, "error": "403"},
                {"source": "tc", "status": "failed", "items": 0, "error": "timeout"},
            ])
            self.assertEqual((summary["worked"], summary["blocked"], summary["failed"], summary["items"]), (1, 1, 1, 5))
            self.assertEqual(store.data["sources_health"]["zoom"]["status"], "blocked")


class QueueTests(unittest.TestCase):
    def test_migrate_legacy_v1_queue(self) -> None:
        raw = {
            "schema_version": 1,
            "queue": [
                {
                    "id": "old_1",
                    "platform": "bale",
                    "status": "pending",
                    "title": "قدیمی",
                    "body": "خط اول\n\nخط دوم",
                    "scheduled_at": "2026-12-17T11:00:00+00:00",
                    "source_url": "https://example.com/a",
                    "credit": "Example",
                    "hashtags": "#a #b",
                    "score": "8.2",
                },
                {
                    "id": "old_2",
                    "status": "published",
                    "title": "منتشرشده",
                    "text": "متن",
                    "message_id": 55,
                    "published_at": "2026-12-16T10:00:00+00:00",
                    "entity": "Gemini",
                },
            ],
        }
        migrated = migrate_queue(raw)
        self.assertEqual(migrated["schema_version"], QUEUE_SCHEMA_VERSION)
        self.assertEqual(len(migrated["posts"]), 2)
        self.assertEqual(migrated["schema_version"], 2)
        self.assertEqual(raw["schema_version"], 1)  # not mutated
        first = Post.from_dict(migrated["posts"][0])
        self.assertEqual(first.id, "old_1")
        self.assertEqual(first.variants["bale"].platform, "bale")
        self.assertEqual(first.variants["bale"].status, "queued")
        self.assertEqual(first.variants["bale"].scheduled_at, "2026-12-17T11:00:00+00:00")
        self.assertEqual(len(first.body_blocks), 2)
        self.assertEqual(first.hashtags, ["#a", "#b"])
        self.assertEqual(first.quality, {"score": 8.2})
        self.assertEqual(first.source["url"], "https://example.com/a")
        self.assertEqual(first.source["publisher"], "Example")
        second = Post.from_dict(migrated["posts"][1])
        self.assertEqual(second.variants["telegram"].status, "published")
        self.assertEqual(second.variants["telegram"].external_id, "55")
        self.assertEqual(second.entities, ["Gemini"])
        self.assertEqual(second.origin, "legacy")

        # a plain list is also treated as legacy
        listed = migrate_queue([{"id": "x", "body": "سلام"}])
        self.assertEqual(listed["schema_version"], 2)
        self.assertEqual(Post.from_dict(listed["posts"][0]).variants["telegram"].status, "queued")

    def test_queue_store_roundtrip_and_find(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "queue.json"
            store = QueueStore.load(path)
            self.assertEqual(store.posts, [])
            post = make_post("p_20261217_abc111", platforms=("telegram", "bale"))
            store.add(post)
            with self.assertRaises(ValueError):
                store.add(make_post("p_20261217_abc111"))
            store.save()
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(raw["schema_version"], 2)
            loaded = QueueStore.load(path)
            self.assertEqual(len(loaded.posts), 1)
            self.assertEqual(loaded.find("p_20261217_abc111").id, "p_20261217_abc111")
            self.assertEqual(loaded.find("p_20261217").id, "p_20261217_abc111")
            self.assertEqual(loaded.find("p_2026").id, "p_20261217_abc111")
            loaded.add(make_post("p_20261217_xyz999"))
            self.assertIsNone(loaded.find("p_20261217_"))  # ambiguous prefix

    def test_queued_variants_order_and_due(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "queue.json"
            store = QueueStore(path)
            future = make_post("p_future", scheduled_at=to_iso(NOW + timedelta(hours=1)))
            due = make_post("p_due", scheduled_at=to_iso(NOW - timedelta(minutes=30)))
            pinned = make_post("p_pinned", scheduled_at=to_iso(NOW - timedelta(minutes=5)))
            pinned.priority = 100
            breaking = make_post("p_break", scheduled_at=to_iso(NOW - timedelta(minutes=5)))
            breaking.breaking = True
            later = make_post("p_later", scheduled_at=to_iso(NOW - timedelta(minutes=40)))
            backed_off = make_post("p_backoff", scheduled_at=to_iso(NOW - timedelta(hours=1)), next_attempt_at=to_iso(NOW + timedelta(minutes=10)))
            awaiting = make_post("p_wait", status="awaiting_approval", scheduled_at=to_iso(NOW - timedelta(hours=1)))
            for item in (future, due, pinned, breaking, later, backed_off, awaiting):
                store.add(item)
            result = [post.id for post, variant in store.queued_variants(NOW, "telegram")]
            self.assertEqual(result, ["p_break", "p_pinned", "p_later", "p_due"])
            self.assertEqual([p.id for p, _ in store.queued_variants(NOW, "bale")], [])
            self.assertEqual(store.next_for_platform("telegram")[0].id, "p_backoff")
            self.assertEqual([p.id for p, _ in store.upcoming(3)], ["p_backoff", "p_wait", "p_later"])

    def test_lifecycle_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = QueueStore(Path(tmp) / "queue.json")
            post = make_post("p_life", status="awaiting_approval", platforms=("telegram", "bale"))
            store.add(post)

            self.assertEqual(store.approve("p_life", "telegram", by="admin", now=NOW), 1)
            self.assertEqual(post.variants["telegram"].status, "queued")
            self.assertEqual(post.variants["telegram"].approved_by, "admin")
            self.assertEqual(post.variants["bale"].status, "awaiting_approval")

            self.assertEqual(store.approve("p_life", by="admin", now=NOW), 1)
            self.assertEqual(post.variants["bale"].approved_by, "admin")

            self.assertEqual(store.edit_text("p_life", "متن تازه\n\nبند دوم", now=NOW), True)
            self.assertEqual(len(post.body_blocks), 2)
            self.assertEqual(post.variants["telegram"].text, "")
            self.assertFalse(store.edit_text("p_life", "   "))
            self.assertFalse(store.edit_text("missing", "x"))
            self.assertTrue(store.edit_text("p_life", "فقط تلگرام", "telegram", now=NOW))
            self.assertEqual(post.variants["telegram"].text, "فقط تلگرام")
            self.assertFalse(store.edit_text("p_life", "x", "unknown"))
            self.assertEqual(len(effective_blocks(post, post.variants["telegram"])), 1)

            target = to_iso(NOW + timedelta(hours=3))
            self.assertEqual(store.reschedule("p_life", target, "bale", now=NOW), 1)
            self.assertEqual(post.variants["bale"].scheduled_at, target)
            self.assertNotEqual(post.variants["telegram"].scheduled_at, target)
            self.assertEqual(store.reschedule("p_life", target, now=NOW), 2)

            outcome = store.publish_now("p_life", now=NOW)
            self.assertEqual(outcome, {"scheduled": 2, "needs_image": 0})
            self.assertEqual(post.variants["telegram"].scheduled_at, to_iso(NOW))
            self.assertEqual(post.variants["bale"].status, "queued")

            self.assertEqual(store.pin("p_life", now=NOW), 100)
            self.assertEqual(post.priority, 100)

            found = store.find_variant("p_life", "telegram")
            self.assertIsNotNone(found)
            self.assertEqual(store.mark_published("p_life", "telegram", "ext-9", NOW, meta={"parts": ["text"]})[1].status, "published")
            self.assertEqual(post.variants["telegram"].external_id, "ext-9")
            self.assertEqual(post.variants["telegram"].published_at, to_iso(NOW))

            # failures: retry then failed
            post3 = make_post("p_fail", platforms=("telegram",))
            store.add(post3)
            self.assertEqual(store.register_failure("p_fail", "telegram", "boom", "transient", NOW, retryable=True, max_attempts=2, retry_base_minutes=10, retry_max_minutes=30), "retry")
            self.assertEqual(post3.variants["telegram"].attempts, 1)
            self.assertEqual(parse_iso(post3.variants["telegram"].next_attempt_at), NOW + timedelta(minutes=10))
            self.assertEqual(store.register_failure("p_fail", "telegram", "boom again", "transient", NOW + timedelta(minutes=11), retryable=True, max_attempts=2), "failed")
            self.assertEqual(post3.variants["telegram"].status, "failed")
            self.assertIsNone(post3.variants["telegram"].next_attempt_at)
            # non-retryable fails immediately
            post4 = make_post("p_fmt", platforms=("telegram",))
            store.add(post4)
            self.assertEqual(store.register_failure("p_fmt", "telegram", "bad html", "format", NOW, retryable=False), "failed")
            self.assertEqual(post4.variants["telegram"].status, "failed")
            self.assertEqual(store.register_failure("missing", "telegram", "x", "format", NOW), "failed")

    def test_mark_assisted_skip_and_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = QueueStore(Path(tmp) / "queue.json")
            post = make_post("p_assist", platforms=("telegram", "bale"))
            store.add(post)
            store.mark_assisted("p_assist", "bale", "asst_bale_p_assist", "geo blocked", NOW)
            self.assertEqual(post.variants["bale"].status, "assisted")
            self.assertEqual(post.variants["bale"].assisted_pack_id, "asst_bale_p_assist")
            self.assertEqual(post.variants["bale"].error_kind, "geo_blocked")
            self.assertEqual(store.skip("p_assist", "telegram", "reason", NOW), 1)
            self.assertEqual(post.variants["telegram"].status, "skipped")
            self.assertEqual(store.skip("p_assist", "telegram", now=NOW), 0)
            self.assertEqual(store.skip("nope", now=NOW), 0)
            # assisted is still live, skipped is not
            self.assertEqual(store.status_counts(), {"assisted": 1, "skipped": 1})
            self.assertTrue(post.is_live)
            self.assertEqual(store.skip("p_assist", now=NOW), 1)
            self.assertFalse(post.is_live)

    def test_prune_keeps_live_and_recent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = QueueStore(Path(tmp) / "queue.json")
            old_done = make_post("p_old_done", status="published", platforms=("telegram",), published_at=to_iso(NOW - timedelta(days=30)))
            old_created = make_post("p_old_created", status="skipped", platforms=("telegram",))
            old_created.created_at = old_created.updated_at = to_iso(NOW - timedelta(days=30))
            recent_done = make_post("p_recent", status="failed", platforms=("telegram",))
            live_future = make_post("p_live_future", status="queued", scheduled_at=to_iso(NOW + timedelta(days=20)))
            live_future.created_at = live_future.updated_at = to_iso(NOW - timedelta(days=40))
            for item in (old_done, old_created, recent_done, live_future):
                store.add(item)
            removed = store.prune(NOW, keep_days=14)
            self.assertEqual(removed, 2)
            self.assertEqual({p.id for p in store.posts}, {"p_recent", "p_live_future"})


class ApprovalTests(unittest.TestCase):
    def test_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp, extra={"content": {"approval": {"mode": "always", "started_at": ""}}})
            cfg = project.cfg
            state = StateStore.load(cfg.path("state"))
            state.ensure_first_run(NOW - timedelta(days=30))
            self.assertEqual(approval_mode(cfg), "always")
            self.assertTrue(approval_required(cfg, state, make_post(quality=9.9), NOW))
            self.assertIn("همیشه", approval_mode_summary(cfg, state, NOW))

            project.reconfigure(extra={"content": {"approval": {"mode": "off"}}}, platforms=project.data["platforms"])
            cfg = project.cfg
            self.assertFalse(approval_required(cfg, state, make_post(quality=1.0), NOW))
            self.assertEqual(initial_variant_status(cfg, state, make_post(), NOW), "queued")

            project.reconfigure(extra={"content": {"approval": {"mode": "auto", "min_quality_score": 7.5}}}, platforms=project.data["platforms"])
            cfg = project.cfg
            self.assertTrue(approval_required(cfg, state, make_post(quality=7.0), NOW))
            self.assertFalse(approval_required(cfg, state, make_post(quality=8.0), NOW))
            self.assertEqual(initial_variant_status(cfg, state, make_post(quality=7.0), NOW), "awaiting_approval")
            self.assertIn("خودکار", approval_mode_summary(cfg, state, NOW))

    def test_initial_mode_days(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp, extra={"content": {"approval": {"mode": "initial", "initial_days": 14, "min_quality_score": 7.5, "started_at": ""}}})
            cfg = project.cfg
            state = StateStore.load(cfg.path("state"))
            state.ensure_first_run(NOW - timedelta(days=2))
            self.assertTrue(approval_required(cfg, state, make_post(quality=9.9), NOW))
            summary = approval_mode_summary(cfg, state, NOW)
            self.assertIn("روزهای اولیه", summary)
            state.data["first_run_at"] = to_iso(NOW - timedelta(days=20))
            self.assertFalse(approval_required(cfg, state, make_post(quality=9.0), NOW))
            self.assertTrue(approval_required(cfg, state, make_post(quality=6.0), NOW))
            self.assertIn("خودکار", approval_mode_summary(cfg, state, NOW))

    def test_started_at_overrides_first_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            started = to_iso(NOW - timedelta(days=1))
            project = TempProject(tmp, extra={"content": {"approval": {"mode": "initial", "initial_days": 14, "started_at": started}}})
            cfg = project.cfg
            state = StateStore.load(cfg.path("state"))
            state.ensure_first_run(NOW - timedelta(days=100))
            self.assertTrue(approval_required(cfg, state, make_post(quality=9.9), NOW))


class RenderingTests(unittest.TestCase):
    def _rich_post(self) -> Post:
        post = Post(
            id="p_render",
            language="fa",
            title="عنوان <تست> & نمونه",
            body_blocks=[
                {"kind": "paragraph", "text": "پاراگراف با <b>تگ</b> و &"},
                {"kind": "heading", "text": "زیرعنوان"},
                {"kind": "list", "ordered": True, "items": ["یک", "دو"]},
                {"kind": "list", "ordered": False, "items": ["الف", "ب"]},
                {"kind": "code", "text": "print('سلام')"},
                {"kind": "quote", "text": "نقل قول", "attribution": "نویسنده"},
                {"kind": "poll", "question": "کدام ابزار؟", "options": ["اول", "دوم", "سوم"]},
            ],
            hashtags=["#هوش_مصنوعی", "#تست"],
            cta={"text_fa": "عضویت در کانال", "url": "https://t.me/lumina"},
            source={"url": "https://example.com/news", "publisher": "Example News", "title": "Example"},
        )
        post.variants["telegram"] = Variant(platform="telegram", scheduled_at=to_iso(NOW))
        return post

    def test_render_plain(self) -> None:
        post = self._rich_post()
        text = render_plain(post, post.variants["telegram"], signature="— لومینا")
        self.assertIn("عنوان <تست> & نمونه", text)
        self.assertIn("1. یک\n2. دو", text)
        self.assertIn("• الف\n• ب", text)
        self.assertIn("«نقل قول» — نویسنده", text)
        self.assertIn("📊 کدام ابزار؟\n1. اول\n2. دوم\n3. سوم", text)
        self.assertIn("🔗 منبع: Example News — https://example.com/news", text)
        self.assertIn("عضویت در کانال https://t.me/lumina", text)
        self.assertTrue(text.endswith("#هوش_مصنوعی #تست\n\n— لومینا"))
        no_polls = render_plain(post, None, include_polls=False)
        self.assertNotIn("📊", no_polls)
        self.assertIn("print('سلام')", no_polls)

    def test_render_plain_english_source_label(self) -> None:
        post = Post(id="p_en", language="en", title="T", body_blocks=[{"kind": "paragraph", "text": "Body"}], source={"url": "https://example.com/x", "publisher": "Src"})
        text = render_plain(post)
        self.assertIn("🔗 Source: Src — https://example.com/x", text)
        # unsafe source URL is omitted
        post.source = {"url": "javascript:alert(1)", "publisher": "Bad"}
        self.assertNotIn("javascript", render_plain(post))

    def test_render_html_escapes_and_capabilities(self) -> None:
        post = self._rich_post()
        html = render_html(post, post.variants["telegram"], signature="امضا", blockquote=True, pre=True)
        self.assertIn("<b>عنوان &lt;تست&gt; &amp; نمونه</b>", html)
        self.assertIn("پاراگراف با &lt;b&gt;تگ&lt;/b&gt; و &amp;", html)
        self.assertIn("<blockquote>نقل قول</blockquote>", html)
        self.assertIn("<pre>print(&#x27;سلام&#x27;)</pre>" if "&#x27;" in html else "<pre>print(", html)
        self.assertIn('🔗 منبع: <a href="https://example.com/news">Example News</a>', html)
        self.assertIn('<a href="https://t.me/lumina">https://t.me/lumina</a>', html)
        self.assertIn("<b>📊 کدام ابزار؟</b>", html)
        self.assertIn("3. سوم", html)
        # without blockquote/pre capabilities
        plainish = render_html(post, None, blockquote=False, pre=False)
        self.assertNotIn("<blockquote>", plainish)
        self.assertIn("«نقل قول» — نویسنده", plainish)
        self.assertNotIn("<pre>", plainish)
        self.assertNotIn("📊", render_html(post, None, include_polls=False))

    def test_variant_text_override(self) -> None:
        post = self._rich_post()
        post.variants["telegram"].text = "خط اول\n\nخط دوم <b>خام</b>"
        post.variants["telegram"].hashtags = ["#فقط_تلگرام"]
        html = render_html(post, post.variants["telegram"])
        self.assertIn("خط اول", html)
        self.assertIn("خط دوم &lt;b&gt;خام&lt;/b&gt;", html)
        self.assertNotIn("پاراگراف با", html)
        self.assertIn("#فقط_تلگرام", html)
        self.assertNotIn("#تست", html)

    def test_split_html_balanced_and_bounded(self) -> None:
        link = '<a href="https://example.com/a/very/long/path">لینک نمونه</a>'
        paragraphs = [f"<b>بخش {i}</b>\n" + ("متن آزمایشی طولانی برای تست تقسیم پیام. " * 12) + link for i in range(6)]
        text = "\n\n".join(paragraphs)
        chunks = split_html(text, limit=600)
        self.assertGreater(len(chunks), 2)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 600)
            self.assertLessEqual(visible_len(chunk), 600)
            self.assertEqual(chunk.count("<b>"), chunk.count("</b>"), chunk[:80])
            self.assertEqual(chunk.count("<a "), chunk.count("</a>"))
        combined = "".join(chunks)
        self.assertEqual(combined.count("متن آزمایشی"), text.count("متن آزمایشی"))
        self.assertEqual(combined.count("لینک نمونه"), text.count("لینک نمونه"))
        # short text stays in one chunk, empty gives []
        self.assertEqual(split_html("سلام", 300), ["سلام"])
        self.assertEqual(split_html("   ", 300), [])
        with self.assertRaises(ValueError):
            split_html("x" * 1000, limit=50)

    def test_truncate_html_visible_keeps_entities(self) -> None:
        html = "<b>" + "a&amp;b " * 40 + "</b>"
        cut = truncate_html_visible(html, 50)
        self.assertLessEqual(visible_len(cut), 50)
        self.assertNotIn("&am…", cut.replace("…", ""))
        self.assertTrue(cut.endswith("</b>"))
        self.assertEqual(truncate_html_visible("کوتاه", 100), "کوتاه")


class SchedulingTests(unittest.TestCase):
    def test_parse_local_datetime(self) -> None:
        with env():
            cfg = Config({}, root=Path("/tmp"))
            parsed = parse_local_datetime(cfg, "2026-12-18 18:30")
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed.astimezone(timezone.utc), datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc))
            parsed_t = parse_local_datetime(cfg, "2026-12-18T08:15")
            self.assertEqual(parsed_t.astimezone(timezone.utc), datetime(2026, 12, 18, 4, 45, tzinfo=timezone.utc))
            parsed_z = parse_local_datetime(cfg, "2026-12-18T15:00:00Z")
            self.assertEqual(parsed_z, datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc))
            day_only = parse_local_datetime(cfg, "2026-12-18")
            self.assertEqual(day_only.astimezone(timezone.utc), datetime(2026, 12, 17, 20, 30, tzinfo=timezone.utc))
            self.assertIsNone(parse_local_datetime(cfg, "فردا ساعت ۵"))
            self.assertIsNone(parse_local_datetime(cfg, ""))

    def test_time_windows(self) -> None:
        self.assertTrue(in_time_window(datetime(2026, 12, 18, 8, 0), "08:00", "23:00"))
        self.assertTrue(in_time_window(datetime(2026, 12, 18, 23, 0), "08:00", "23:00"))
        self.assertFalse(in_time_window(datetime(2026, 12, 18, 23, 1), "08:00", "23:00"))
        self.assertFalse(in_time_window(datetime(2026, 12, 18, 7, 59), "08:00", "23:00"))
        self.assertTrue(in_time_window(datetime(2026, 12, 18, 23, 30), "22:00", "02:00"))
        self.assertTrue(in_time_window(datetime(2026, 12, 18, 1, 0), "22:00", "02:00"))
        self.assertFalse(in_time_window(datetime(2026, 12, 18, 2, 30), "22:00", "02:00"))
        self.assertFalse(in_time_window(datetime(2026, 12, 18, 12, 0), "22:00", "02:00"))
        self.assertTrue(in_time_window(datetime(2026, 12, 18, 12, 0), "bad", "values"))

    def test_platform_window_and_formatting(self) -> None:
        with env():
            cfg = Config({"schedule": {"windows": {"telegram": {"start": "08:00", "end": "23:00"}, "x": {"start": "17:00", "end": "23:30"}}}}, root=Path("/tmp"))
            # 12:00 UTC = 15:30 Tehran (inside telegram window)
            self.assertTrue(platform_window_allows(cfg, "telegram", NOW))
            self.assertFalse(platform_window_allows(cfg, "x", NOW))
            # 14:30 UTC = 18:00 Tehran
            self.assertTrue(platform_window_allows(cfg, "x", datetime(2026, 12, 17, 14, 30, tzinfo=timezone.utc)))
            self.assertTrue(platform_window_allows(cfg, "bale", NOW))  # no window -> allowed
            local = to_local(cfg, NOW)
            self.assertEqual(local.hour, 15)
            self.assertEqual(local.minute, 30)
            self.assertEqual(format_local_short(cfg, NOW), "12-17 15:30")
            self.assertEqual(format_local_short(cfg, None), "—")

    def test_jitter_and_iso_in_minutes(self) -> None:
        base = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        rng1 = random.Random(42)
        rng2 = random.Random(42)
        moved = apply_jitter(base, 6, rng1)
        self.assertEqual(moved, apply_jitter(base, 6, rng2))
        self.assertLessEqual(abs((moved - base).total_seconds()), 6 * 60)
        self.assertEqual(apply_jitter(base, 0), base)
        self.assertEqual(iso_in_minutes(15, NOW), to_iso(NOW + timedelta(minutes=15)))


class ToolsKBTests(unittest.TestCase):
    def test_find_and_staleness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp)
            kb = ToolsKB.load(project.cfg.path("tools"))
            self.assertGreaterEqual(len(kb.tools), 10)
            self.assertEqual(kb.find("chatgpt")["id"], "chatgpt")
            self.assertEqual(kb.find("CHATGPT")["id"], "chatgpt")
            self.assertEqual(kb.find("کلود")["id"], "claude")
            self.assertEqual(kb.find("note")["id"], "notebooklm")
            self.assertIsNone(kb.find("not"))  # ambiguous: notebooklm / notion-ai
            self.assertIsNone(kb.find("does-not-exist"))
            chatgpt = kb.find("chatgpt")
            self.assertFalse(chatgpt["verified"])
            self.assertFalse(kb.is_fresh(chatgpt, NOW))
            self.assertFalse(kb.is_access_verified(chatgpt, NOW))
            self.assertEqual(len(kb.stale_tools(NOW)), len(kb.tools))

    def test_verify_updates_file_and_expires(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp)
            path = project.cfg.path("tools")
            kb = ToolsKB.load(path)
            tool = kb.verify("gemini", access_status="vpn", note="با فیلترشکن کار می‌کند", now=NOW, by="admin_bot")
            self.assertTrue(tool["verified"])
            self.assertEqual(tool["verified_at"], "2026-12-17")
            self.assertEqual(tool["access_iran"], "vpn")
            self.assertEqual(tool["access_note"], "با فیلترشکن کار می‌کند")
            self.assertTrue(kb.is_access_verified(tool, NOW))
            reloaded = ToolsKB.load(path)
            fresh = reloaded.find("gemini")
            self.assertTrue(fresh["verified"])
            self.assertEqual(fresh["access_iran"], "vpn")
            self.assertTrue(fresh["verified"])
            row = next(item for item in reloaded.for_dashboard(NOW) if item["id"] == "gemini")
            self.assertTrue(row["fresh"])
            self.assertFalse(row["stale"])
            self.assertTrue(row["access_verified"])
            # 61 days later it becomes stale
            later = NOW + timedelta(days=61)
            self.assertFalse(reloaded.is_fresh(tool, later))
            self.assertFalse(reloaded.is_access_verified(tool, later))
            row_later = next(item for item in reloaded.for_dashboard(later) if item["id"] == "gemini")
            self.assertTrue(row_later["stale"])
            self.assertTrue(row_later["fresh"] is False)

    def test_verify_errors_and_add(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp)
            kb = ToolsKB.load(project.cfg.path("tools"))
            with self.assertRaises(ConfigError):
                kb.verify("no-such-tool", now=NOW)
            with self.assertRaises(ConfigError):
                kb.verify("chatgpt", access_status="maybe", now=NOW)
            added = kb.add({"name": "New Tool", "what": "does things", "url": "https://example.com"}, now=NOW)
            self.assertEqual(added["id"], "new-tool")
            self.assertEqual(added["access_iran"], "unknown")
            self.assertEqual(kb.find("new-tool")["name"], "New Tool")
            with self.assertRaises(ConfigError):
                kb.add({"name": "New Tool"})
            with self.assertRaises(ConfigError):
                kb.add({"name": ""})
            with self.assertRaises(ConfigError):
                kb.add({"name": "Bad Status", "access_iran": "bogus"})
            self.assertEqual(set(ACCESS_STATUSES), {"free", "vpn", "sanctioned", "blocked", "unknown"})


if __name__ == "__main__":
    unittest.main()
