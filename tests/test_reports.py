"""Part 4: automated daily/weekly reports, growth tracking, dashboard + CLI/admin wiring."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from bot.admin.router import CommandParseError, build_command_request, parse_admin_command
from bot.admin.service import apply_admin_command
from bot.admin.texts import HELP_TEXT
from bot.cli import build_parser
from bot.commands.processor import process_commands
from bot.dashboard import build_dashboard_payload
from bot.errors import ConfigError
from bot.queue import QueueStore
from bot.reports import (
    REPORT_SCHEMA_VERSION,
    build_report,
    generate_report,
    growth_series,
    latest_report,
    load_reports,
    prune_reports,
    report_filename,
    run_due_reports,
)
from bot.state import StateStore
from bot.utils import to_iso

from tests.helpers import NOW, TempProject, both_platforms, env, make_post


def _seed_report_state(tmp: str, *, extra: dict | None = None):
    project = TempProject(
        tmp,
        platforms=both_platforms(),
        extra={"admin": {"chat_id": "999"}, "content": {"approval": {"mode": "off"}}, **(extra or {})},
    )
    cfg = project.cfg
    state = StateStore.load(cfg.path("state"))
    queue = QueueStore.load(cfg.path("queue"))
    day = cfg.local_day(NOW)

    state.bump_daily("telegram", "published", day, 2)
    state.bump_daily("telegram", "planned", day, 1)
    state.bump_daily("bale", "failed", day, 1)
    state.bump_daily("x", "skipped", day, 1)
    state.bump_daily("instagram", "assisted", day, 1)

    post = make_post("p_rep_1", status="published", platforms=("telegram",), now=NOW)
    state.record_published(post, "telegram", now=NOW, day=day)
    state.record_editor_log(day, {
        "at": to_iso(NOW),
        "generated": [
            {"post_id": "p_rep_1", "language": "fa", "angle": "tips_1", "score": 8.4, "platforms": ["telegram"], "needs_verification": True},
            {"post_id": "p_rep_2", "language": "en", "angle": "news_1", "score": 7.9, "platforms": ["x"], "needs_verification": False},
        ],
        "rejected": [
            {"language": "fa", "angle": "tips_2", "score": 5.1, "issue_codes": ["banned_phrase", "low_score"]},
        ],
        "errors": ["provider timeout"],
    })
    state.record_sources_day(day, [
        {"source": "hn", "status": "ok", "items": 4},
        {"source": "tc", "status": "failed", "error": "timeout"},
        {"source": "ars", "status": "blocked", "error": "403"},
    ])
    state.record_platform_event("bale", "geo_blocked", "runner blocked", NOW)
    state.record_platform_event("telegram", "recovered", "ok", NOW)
    state.record_platform_event("bale", "failed", "old event", NOW - timedelta(days=3))
    state.record_health("bale", {"ok": False, "error_kind": "geo_blocked", "message": "blocked", "latency_ms": 0}, NOW)
    state.record_health("telegram", {"ok": True, "message": "ok", "latency_ms": 5}, NOW)
    state.record_growth("2026-12-15", "telegram", 100)
    state.record_growth(day, "telegram", 130)
    state.record_growth("2026-12-10", "bale", 50)
    state.record_growth(day, "bale", 45)

    queue.add(make_post("p_rep_img", status="needs_image", platforms=("telegram",), now=NOW))
    queue.add(make_post("p_rep_ok", status="awaiting_approval", platforms=("telegram",), now=NOW))
    state.save()
    queue.save()
    return project, cfg, state, queue, day


class ReportBuildTests(unittest.TestCase):
    def test_daily_report_metrics_platforms_alerts_and_queue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, cfg, state, queue, day = _seed_report_state(tmp)
            report = build_report(cfg, state, "daily", day=day, queue=queue, now=NOW)
            self.assertEqual(report["schema_version"], REPORT_SCHEMA_VERSION)
            self.assertEqual(report["kind"], "daily")
            self.assertEqual(report["period_start"], day)
            self.assertEqual(report["period_end"], day)
            self.assertEqual(report["file"], report_filename(report))
            self.assertEqual(report["timezone"], cfg.timezone_name)

            metrics = report["metrics"]
            self.assertEqual(metrics["published"], 2)
            self.assertEqual(metrics["failed"], 1)
            self.assertEqual(metrics["skipped"], 1)
            self.assertEqual(metrics["assisted"], 1)
            self.assertEqual(metrics["planned"], 1)
            self.assertEqual(metrics["generated"], 2)
            self.assertEqual(metrics["rejected"], 1)
            self.assertEqual(metrics["editor_errors"], 1)
            self.assertEqual(metrics["needs_verification"], 1)
            self.assertEqual(metrics["sources_worked"], 1)
            self.assertEqual(metrics["sources_failed"], 1)
            self.assertEqual(metrics["sources_blocked"], 1)
            self.assertEqual(metrics["source_items"], 4)

            editorial = report["editorial"]
            self.assertEqual(editorial["languages"], {"fa": 1, "en": 1})
            self.assertEqual(editorial["issue_codes"], {"banned_phrase": 1, "low_score": 1})
            self.assertEqual(editorial["published_posts"], 1)
            self.assertEqual(editorial["published_types"], {"tutorial": 1})
            self.assertEqual(editorial["published_languages"], {"fa": 1})
            self.assertEqual(editorial["days"][day], {"generated": 2, "rejected": 1, "errors": 1})

            sources = report["sources"]
            self.assertEqual(sources["worked"], 1)
            self.assertEqual(sources["failed"], 1)
            self.assertEqual(sources["blocked"], 1)
            self.assertEqual(sources["items"], 4)
            self.assertEqual(sources["sources"]["hn"]["ok"], 1)
            self.assertEqual(sources["sources"]["tc"]["failed"], 1)
            self.assertEqual(sources["sources"]["ars"]["blocked"], 1)

            platforms = report["platforms"]
            self.assertEqual(platforms["telegram"]["published"], 2)
            self.assertEqual(platforms["bale"]["failed"], 1)
            self.assertEqual(platforms["x"]["skipped"], 1)
            self.assertEqual(platforms["instagram"]["assisted"], 1)
            self.assertEqual(platforms["bale"]["health"]["status"], "geo_blocked")
            self.assertEqual(platforms["telegram"]["growth"]["delta"], 30)
            self.assertEqual(platforms["bale"]["growth"]["delta"], -5)
            self.assertEqual(platforms["bale"]["events"], {"geo_blocked": 1})
            self.assertEqual(report["events"], {"bale:geo_blocked": 1, "telegram:recovered": 1})

            self.assertEqual(report["growth"]["platforms"]["telegram"]["latest"], 130)
            self.assertEqual(report["growth"]["recorded_days"], [day])
            self.assertEqual(report["queue"], {"live": 2, "statuses": {"needs_image": 1, "awaiting_approval": 1}})

            alert_codes = {alert["code"] for alert in report["alerts"]}
            for code in ("failed_sends", "assisted", "geo_blocked", "sources", "rejected",
                         "needs_verification", "needs_image", "awaiting_approval", "growth_drop"):
                self.assertIn(code, alert_codes)
            self.assertIn("گزارش روزانه", report["summary"])
            self.assertIn("تلگرام 130 (+30)", report["summary"])

    def test_weekly_report_covers_seven_days_and_excludes_outside(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, cfg, state, queue, _ = _seed_report_state(tmp)
            state.bump_daily("telegram", "published", "2026-12-12", 1)
            state.bump_daily("telegram", "published", "2026-12-18", 2)
            state.bump_daily("telegram", "published", "2026-12-11", 99)
            state.bump_daily("telegram", "published", "2026-12-19", 99)
            # 20:15 UTC = 23:45 Tehran on 12-18 (inside); 20:45 UTC = 00:15 Tehran on 12-19 (outside).
            state.record_platform_event("telegram", "published", "late", datetime(2026, 12, 18, 20, 15, tzinfo=timezone.utc))
            state.record_platform_event("telegram", "published", "next day", datetime(2026, 12, 18, 20, 45, tzinfo=timezone.utc))
            state.record_growth("2026-12-11", "telegram", 90)
            state.record_growth("2026-12-12", "telegram", 100)
            state.record_growth("2026-12-18", "telegram", 140)
            report = build_report(cfg, state, "weekly", day="2026-12-18", queue=queue, now=NOW)
            self.assertEqual(report["kind"], "weekly")
            self.assertEqual(report["period_start"], "2026-12-12")
            self.assertEqual(report["period_end"], "2026-12-18")
            self.assertEqual(report["file"], "2026-12-18-weekly.json")
            # Seeds from 2026-12-17 (2 published) + 12-12 (1) + 12-18 (2) = 5.
            self.assertEqual(report["metrics"]["published"], 5)
            self.assertEqual(report["growth"]["platforms"]["telegram"]["baseline"], 90)
            self.assertEqual(report["growth"]["platforms"]["telegram"]["baseline_day"], "2026-12-11")
            self.assertEqual(report["growth"]["platforms"]["telegram"]["latest"], 140)
            self.assertEqual(report["growth"]["platforms"]["telegram"]["delta"], 50)
            # Telegram growth snapshots inside the weekly window: 12-12, 12-15, 12-17, 12-18.
            self.assertEqual(report["growth"]["platforms"]["telegram"]["recorded_days"], 4)
            # Events are converted to the configured local timezone before day matching.
            self.assertEqual(report["platforms"]["telegram"]["events"].get("published"), 1)
            self.assertEqual(report["events"]["telegram:published"], 1)
            self.assertIn("گزارش هفتگی", report["summary"])

    def test_no_publish_alert_and_validation_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, cfg, state, queue, day = _seed_report_state(tmp)
            state.data["daily"][day] = {"planned": {"telegram": 1}}
            state.data["editor_log"] = {}
            state.data["sources_daily"] = {}
            state.data["platform_events"] = []
            state.data["growth"] = {}
            state.record_health("bale", {"ok": True, "message": "ok"}, NOW)
            report = build_report(cfg, state, "daily", day=day, now=NOW)
            self.assertIn("no_publish", {alert["code"] for alert in report["alerts"]})
            with self.assertRaises(ConfigError):
                build_report(cfg, state, "monthly", day=day, now=NOW)
            with self.assertRaises(ConfigError):
                build_report(cfg, state, "daily", day="not-a-day", now=NOW)

    def test_report_filename_helpers(self) -> None:
        self.assertEqual(report_filename({"kind": "daily", "date": "2026-12-17"}), "2026-12-17.json")
        self.assertEqual(report_filename({"kind": "weekly", "period_end": "2026-12-18"}), "2026-12-18-weekly.json")


class ReportPersistenceTests(unittest.TestCase):
    def test_generate_writes_metadata_without_overwrite_unless_forced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, cfg, state, queue, day = _seed_report_state(tmp)
            report = generate_report(cfg, state, "daily", day=day, queue=queue, now=NOW)
            path = cfg.path("reports_dir") / report["file"]
            self.assertTrue(path.exists())
            stored = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(stored["metrics"]["published"], 2)
            self.assertEqual(state.data["reports"]["last_daily_date"], day)
            self.assertEqual(state.data["reports"]["last_kind"], "daily")
            self.assertEqual(state.data["reports"]["last_file"], report["file"])
            self.assertEqual(state.data["reports"]["last_report_at"], to_iso(NOW))
            self.assertIn("گزارش روزانه", state.data["reports"]["last_summary"])

            # Change state; without force the existing file stays untouched.
            state.bump_daily("telegram", "published", day, 5)
            generate_report(cfg, state, "daily", day=day, queue=queue, now=NOW)
            unchanged = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(unchanged["metrics"]["published"], 2)
            self.assertEqual(state.data["reports"]["last_summary"], unchanged["summary"])

            generate_report(cfg, state, "daily", day=day, queue=queue, now=NOW, force=True)
            replaced = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(replaced["metrics"]["published"], 7)

            # write=False leaves no trace on disk or in state metadata.
            state.data["reports"]["last_daily_date"] = None
            before_files = {p.name for p in cfg.path("reports_dir").glob("*.json")}
            preview = generate_report(cfg, state, "weekly", day=day, queue=queue, now=NOW, write=False)
            after_files = {p.name for p in cfg.path("reports_dir").glob("*.json")}
            self.assertEqual(before_files, after_files)
            self.assertFalse((cfg.path("reports_dir") / preview["file"]).exists())
            self.assertIsNone(state.data["reports"]["last_daily_date"])
            self.assertIsNone(state.data["reports"]["last_weekly_date"])

            # load_reports / latest_report return newest-first.
            reports = load_reports(cfg, limit=5)
            self.assertEqual(reports[0]["file"], report["file"])
            self.assertEqual(latest_report(cfg, kind="daily")["file"], report["file"])
            self.assertIsNone(latest_report(cfg, kind="weekly"))
            generate_report(cfg, state, "weekly", day=day, queue=queue, now=NOW)
            self.assertEqual(latest_report(cfg, kind="weekly")["file"], f"{day}-weekly.json")

    def test_prune_by_age_and_max_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp, platforms=both_platforms())
            cfg = project.cfg
            directory = cfg.path("reports_dir")
            (directory / "2020-01-01.json").write_text("{}", encoding="utf-8")
            (directory / "2026-12-17.json").write_text("{}", encoding="utf-8")
            (directory / "2026-12-16-weekly.json").write_text("{}", encoding="utf-8")
            removed = prune_reports(cfg, now=NOW, keep_days=30)
            self.assertEqual(removed, 1)
            self.assertFalse((directory / "2020-01-01.json").exists())
            self.assertTrue((directory / "2026-12-17.json").exists())
            self.assertTrue((directory / "2026-12-16-weekly.json").exists())

            for name in ("2026-12-10.json", "2026-12-11.json", "2026-12-12.json"):
                (directory / name).write_text("{}", encoding="utf-8")
            removed = prune_reports(cfg, now=NOW, keep_days=30, max_files=2)
            self.assertEqual(removed, 3)
            remaining = sorted(p.name for p in directory.glob("*.json"))
            self.assertEqual(remaining, ["2026-12-16-weekly.json", "2026-12-17.json"])

    def test_due_reports_daily_weekly_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp, platforms=both_platforms())
            cfg = project.cfg
            state = StateStore.load(cfg.path("state"))
            queue = QueueStore.load(cfg.path("queue"))
            friday_noon = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)  # Tehran 15:30, 2026-12-18
            dry = run_due_reports(cfg, state, queue=queue, now=friday_noon, dry_run=True)
            self.assertEqual([(e["kind"], e["report"]["date"]) for e in dry], [("daily", "2026-12-17")])
            self.assertFalse(dry[0]["written"])
            self.assertFalse((cfg.path("reports_dir") / "2026-12-17.json").exists())
            self.assertIsNone(state.data["reports"]["last_daily_date"])

            first = run_due_reports(cfg, state, queue=queue, now=friday_noon)
            self.assertEqual([(e["kind"], e["file"]) for e in first], [("daily", "2026-12-17.json")])
            self.assertTrue(first[0]["written"])
            self.assertTrue((cfg.path("reports_dir") / "2026-12-17.json").exists())
            self.assertEqual(state.data["reports"]["last_daily_date"], "2026-12-17")
            self.assertEqual(run_due_reports(cfg, state, queue=queue, now=friday_noon), [])

            # Saturday 00:20 Tehran = Friday 20:50 UTC: daily already recorded, weekly becomes due.
            state.record_report({"kind": "daily", "period_end": "2026-12-18", "summary": "ok", "generated_at": to_iso(friday_noon)})
            saturday_early = datetime(2026, 12, 18, 20, 50, tzinfo=timezone.utc)
            weekly_dry = run_due_reports(cfg, state, queue=queue, now=saturday_early, dry_run=True)
            self.assertEqual([(e["kind"], e["report"]["period_start"], e["report"]["period_end"]) for e in weekly_dry],
                             [("weekly", "2026-12-12", "2026-12-18")])
            self.assertFalse((cfg.path("reports_dir") / "2026-12-18-weekly.json").exists())
            weekly = run_due_reports(cfg, state, queue=queue, now=saturday_early)
            self.assertEqual([(e["kind"], e["file"]) for e in weekly], [("weekly", "2026-12-18-weekly.json")])
            self.assertTrue((cfg.path("reports_dir") / "2026-12-18-weekly.json").exists())
            self.assertEqual(state.data["reports"]["last_weekly_date"], "2026-12-18")
            self.assertEqual(run_due_reports(cfg, state, queue=queue, now=saturday_early), [])

            cfg.data["reports"]["enabled"] = False
            self.assertEqual(run_due_reports(cfg, state, queue=queue, now=friday_noon + timedelta(days=5)), [])

    def test_growth_series_order_limits_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp, platforms=both_platforms())
            state = StateStore.load(project.cfg.path("state"))
            state.record_growth("2026-12-16", "telegram", 100)
            state.record_growth("2026-12-16", "bale", 20)
            state.record_growth("2026-12-14", "telegram", 90)
            state.record_growth("2026-12-17", "telegram", 110)
            series = growth_series(state, limit=10, end_day="2026-12-17")
            self.assertEqual([row["day"] for row in series], ["2026-12-14", "2026-12-16", "2026-12-17"])
            self.assertEqual(series[0], {"day": "2026-12-14", "platforms": {"telegram": 90}, "total": 90})
            self.assertEqual(series[1]["total"], 120)
            self.assertEqual(len(growth_series(state, limit=2, end_day="2026-12-17")), 2)
            self.assertEqual([row["day"] for row in growth_series(state, limit=10, end_day="2026-12-16")],
                             ["2026-12-14", "2026-12-16"])
            only = growth_series(state, limit=10, platforms=["telegram"])
            self.assertEqual(only[1]["platforms"], {"telegram": 100})


class DashboardReportsTests(unittest.TestCase):
    def test_payload_exposes_reports_growth_series_and_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(DASHBOARD_PASSPHRASE="secret-pass-123"):
            project, cfg, state, queue, day = _seed_report_state(tmp, extra={"dashboard": {"reports_limit": 2}})
            generate_report(cfg, state, "daily", day=day, queue=queue, now=NOW)
            state.record_growth(day, "telegram", 130)
            state.save()
            payload = build_dashboard_payload(cfg, state, queue, now=NOW)
            self.assertEqual(payload["reports"][0]["file"], f"{day}.json")
            self.assertEqual(payload["report_meta"]["last_daily_date"], day)
            self.assertEqual(payload["config_summary"]["reports"]["chart_days"], 30)
            self.assertTrue(payload["config_summary"]["reports"]["weekly"])
            self.assertGreaterEqual(len(payload["growth_series"]), 2)
            self.assertEqual(payload["growth_series"][-1]["day"], day)
            self.assertEqual(payload["growth_series"][-1]["total"], 175)  # telegram 130 + bale 45
            dumped = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn("secret-pass-123", dumped)

            # reports_limit caps the list and files sort newest-first.
            (cfg.path("reports_dir") / "2026-12-16.json").write_text(json.dumps({"date": "2026-12-16", "kind": "daily"}), encoding="utf-8")
            payload2 = build_dashboard_payload(cfg, state, queue, now=NOW)
            self.assertEqual([item["date"] for item in payload2["reports"]], [day, "2026-12-16"][:2])
            cfg.data["dashboard"]["reports_limit"] = 1
            payload3 = build_dashboard_payload(cfg, state, queue, now=NOW)
            self.assertEqual(len(payload3["reports"]), 1)


class AdminReportsTests(unittest.TestCase):
    def test_router_parses_report_and_growth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp)
            cfg = project.cfg
            self.assertEqual(parse_admin_command("/report@LuminaBot weekly", "LuminaBot"), ("report", "weekly"))
            self.assertEqual(build_command_request("report", "", cfg), ("report", {"kind": "daily"}))
            self.assertEqual(build_command_request("report", "WEEKLY", cfg), ("report", {"kind": "weekly"}))
            with self.assertRaises(CommandParseError):
                build_command_request("report", "monthly", cfg)
            self.assertEqual(build_command_request("growth", "telegram 120", cfg),
                             ("growth", {"platform": "telegram", "members": 120}))
            self.assertEqual(build_command_request("growth", "Instagram 0", cfg),
                             ("growth", {"platform": "instagram", "members": 0}))
            for bad in ("", "telegram", "telegram abc", "telegram -5", "telegram 1.5"):
                with self.assertRaises(CommandParseError):
                    build_command_request("growth", bad, cfg)
            self.assertIn("/report", HELP_TEXT)
            self.assertIn("/growth", HELP_TEXT)

    def test_report_command_persists_and_dry_run_does_not(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, cfg, state, queue, day = _seed_report_state(tmp)
            result = apply_admin_command("report", {"kind": "daily"}, cfg, state, queue, now=NOW)
            self.assertTrue(result.ok)
            self.assertTrue(result.plain)
            self.assertIn("گزارش روزانه", result.message)
            self.assertEqual(result.changed, ("state", "reports"))
            self.assertTrue((cfg.path("reports_dir") / f"{day}.json").exists())
            self.assertEqual(state.data["reports"]["last_daily_date"], day)

            dry = apply_admin_command("report", {"kind": "weekly"}, cfg, state, queue, now=NOW, dry_run=True)
            self.assertTrue(dry.ok)
            self.assertIn("گزارش هفتگی", dry.message)
            self.assertFalse((cfg.path("reports_dir") / f"{day}-weekly.json").exists())
            self.assertIsNone(state.data["reports"]["last_weekly_date"])

            bad = apply_admin_command("report", {"kind": "monthly"}, cfg, state, queue, now=NOW)
            self.assertFalse(bad.ok)

    def test_growth_command_records_and_validates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, cfg, state, queue, day = _seed_report_state(tmp)
            state.record_growth("2026-12-16", "eitaa", 80)
            result = apply_admin_command("growth", {"platform": "eitaa", "members": 95}, cfg, state, queue, now=NOW)
            self.assertTrue(result.ok)
            self.assertIn("95", result.message)
            self.assertIn("+15", result.message)
            self.assertEqual(state.data["growth"][day]["eitaa"], 95)
            first = apply_admin_command("growth", {"platform": "rubika", "members": 12}, cfg, state, queue, now=NOW)
            self.assertTrue(first.ok)
            self.assertIn("اولین ثبت", first.message)
            self.assertFalse(apply_admin_command("growth", {"platform": "myspace", "members": 5}, cfg, state, queue, now=NOW).ok)
            self.assertFalse(apply_admin_command("growth", {"platform": "telegram", "members": -1}, cfg, state, queue, now=NOW).ok)
            self.assertFalse(apply_admin_command("growth", {"platform": "telegram", "members": "abc"}, cfg, state, queue, now=NOW).ok)

    def test_processor_dry_run_report_command_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp, platforms=both_platforms())
            cfg = project.cfg
            state = StateStore.load(cfg.path("state"))
            queue = QueueStore.load(cfg.path("queue"))
            commands_dir = cfg.path("commands_dir")
            command_path = commands_dir / "cmd_report.json"
            command_path.write_text(json.dumps({
                "id": "cmd_report_1", "action": "report", "params": {"kind": "weekly"},
                "source": "dashboard", "created_at": to_iso(NOW),
            }), encoding="utf-8")
            results = process_commands(cfg, state, queue, dry_run=True, now=NOW)
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0].ok)
            self.assertTrue(command_path.exists())
            self.assertEqual(list(cfg.path("reports_dir").glob("*.json")), [])
            self.assertIsNone(state.data["reports"]["last_weekly_date"])

            results2 = process_commands(cfg, state, queue, dry_run=False, now=NOW)
            self.assertTrue(results2[0].ok)
            self.assertFalse(command_path.exists())
            weekly_file = cfg.path("reports_dir") / f"{cfg.local_day(NOW)}-weekly.json"
            self.assertTrue(weekly_file.exists())
            self.assertEqual(state.data["reports"]["last_weekly_date"], cfg.local_day(NOW))


class ReportsCliTests(unittest.TestCase):
    def _run(self, argv: list[str], cfg):
        parser = build_parser()
        args = parser.parse_args(argv)
        buf = io.StringIO()
        with mock.patch("bot.cli._load_cfg", return_value=cfg):
            with contextlib.redirect_stdout(buf):
                code = args.func(args)
        return code, buf.getvalue(), args

    def test_parser_and_generate_list_show_growth_due(self) -> None:
        parser = build_parser()
        parsed = parser.parse_args(["reports", "generate", "--kind", "weekly", "--day", "2026-12-18", "--force", "--dry-run", "--json"])
        self.assertEqual(parsed.func.__name__, "cmd_reports_generate")
        self.assertEqual(parsed.kind, "weekly")
        self.assertTrue(parsed.force)
        self.assertTrue(parsed.dry_run)
        parsed_due = parser.parse_args(["reports", "due", "--dry-run", "--notify", "--json"])
        self.assertEqual(parsed_due.func.__name__, "cmd_reports_due")
        self.assertTrue(parsed_due.notify)
        parsed_growth = parser.parse_args(["reports", "growth", "telegram", "120", "--dry-run", "--json"])
        self.assertEqual(parsed_growth.func.__name__, "cmd_reports_growth")

        with tempfile.TemporaryDirectory() as tmp, env():
            project, cfg, state, queue, day = _seed_report_state(tmp)
            code, out, _ = self._run(["reports", "generate", "--day", day, "--dry-run", "--json"], cfg)
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertTrue(payload["dry_run"])
            self.assertFalse(payload["written"])
            self.assertEqual(payload["report"]["metrics"]["published"], 2)
            self.assertEqual(list(cfg.path("reports_dir").glob("*.json")), [])

            code, out, _ = self._run(["reports", "generate", "--day", day, "--json"], cfg)
            payload = json.loads(out)
            self.assertEqual(code, 0)
            self.assertTrue(payload["written"])
            self.assertEqual(payload["report"]["file"], f"{day}.json")
            self.assertTrue((cfg.path("reports_dir") / f"{day}.json").exists())

            code, out, _ = self._run(["reports", "list", "--json"], cfg)
            self.assertEqual(json.loads(out)[0]["file"], f"{day}.json")
            code, out, _ = self._run(["reports", "show", "--json"], cfg)
            self.assertEqual(json.loads(out)["file"], f"{day}.json")
            code, out, _ = self._run(["reports", "show"], cfg)
            self.assertIn("گزارش روزانه", out)

            code, out, _ = self._run(["reports", "growth", "telegram", "150", "--day", day, "--dry-run", "--json"], cfg)
            growth_payload = json.loads(out)
            self.assertTrue(growth_payload["dry_run"])
            self.assertEqual(growth_payload["delta"], 50)
            reloaded = StateStore.load(cfg.path("state"))
            self.assertEqual(reloaded.data["growth"][day]["telegram"], 130)

            code, out, _ = self._run(["reports", "growth", "telegram", "150", "--day", day, "--json"], cfg)
            growth_payload = json.loads(out)
            self.assertFalse(growth_payload["dry_run"])
            self.assertEqual(StateStore.load(cfg.path("state")).data["growth"][day]["telegram"], 150)

            # Due dry-run after moving state day forward reports daily without writing.
            state = StateStore.load(cfg.path("state"))
            state.record_report({"kind": "daily", "period_end": "2026-12-17", "summary": "ok", "generated_at": to_iso(NOW)})
            state.data["reports"]["last_weekly_date"] = "2026-12-18"
            state.save()
            with mock.patch("bot.cli.utcnow", return_value=datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)):
                code, out, _ = self._run(["reports", "due", "--dry-run", "--json"], cfg)
            due_payload = json.loads(out)
            self.assertTrue(due_payload["dry_run"])
            self.assertEqual([(e["kind"], e["file"], e["written"]) for e in due_payload["generated"]],
                             [("daily", "2026-12-19.json", False)])
            self.assertFalse((cfg.path("reports_dir") / "2026-12-19.json").exists())

            # Due with --notify and no admin token writes the report and reports the notify error.
            with mock.patch("bot.cli.utcnow", return_value=datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)):
                code, out, _ = self._run(["reports", "due", "--notify", "--json"], cfg)
            due_payload = json.loads(out)
            self.assertEqual(code, 0)
            self.assertEqual([(e["kind"], e["file"], e["written"]) for e in due_payload["generated"]],
                             [("daily", "2026-12-19.json", True)])
            self.assertEqual(due_payload["notified"], 0)
            self.assertTrue(due_payload["notify_errors"])
            self.assertTrue((cfg.path("reports_dir") / "2026-12-19.json").exists())
            self.assertEqual(StateStore.load(cfg.path("state")).data["reports"]["last_daily_date"], "2026-12-19")

    def test_cli_rejects_unknown_platform_and_bad_kind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp)
            with self.assertRaises(ConfigError):
                self._run(["reports", "growth", "myspace", "10", "--dry-run"], project.cfg)
            with self.assertRaises(ConfigError):
                self._run(["reports", "show", "--kind", "monthly"], project.cfg)


if __name__ == "__main__":
    unittest.main()
