"""Dashboard payload, encryption envelope and static export tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bot.dashboard import (
    STATIC_FILES,
    build_dashboard_payload,
    config_summary,
    decrypt_bundle,
    encrypt_bundle,
    export_dashboard,
)
from bot.errors import ConfigError
from bot.queue import QueueStore
from bot.state import StateStore
from bot.tools_kb import ToolsKB
from bot.utils import to_iso

from tests.helpers import NOW, PROJECT_ROOT, TempProject, both_platforms, env, make_post


def _project_with_data(tmp: str):
    project = TempProject(
        tmp,
        platforms=both_platforms(),
        extra={
            "content": {"approval": {"mode": "auto", "min_quality_score": 8.0}},
            "sources": {
                "enabled": True,
                "feeds": [
                    {"name": "hn", "url": "https://news.ycombinator.com/rss", "lang": "en"},
                    {"name": "zoom", "url": "https://www.zoomit.ir/feed/", "lang": "fa"},
                ],
            },
            "dashboard": {"pbkdf2_iterations": 10000, "repo": "owner/lumina", "branch": "main"},
            "channel": {"name": "Lumina"},
        },
    )
    cfg = project.cfg
    state = StateStore.load(cfg.path("state"))
    queue = QueueStore.load(cfg.path("queue"))

    live = make_post("p_live_1", status="queued", platforms=("telegram", "bale"), now=NOW)
    awaiting = make_post(
        "p_await_1", status="awaiting_approval", platforms=("telegram",), now=NOW,
        scheduled_at=to_iso(NOW + __import__("datetime").timedelta(hours=2)),
    )
    done = make_post("p_done_1", status="published", platforms=("telegram",), now=NOW)
    done.updated_at = to_iso(NOW - __import__("datetime").timedelta(hours=1))
    old = make_post("p_old_1", status="published", platforms=("telegram",), now=NOW)
    old.updated_at = to_iso(NOW - __import__("datetime").timedelta(days=30))
    for post in (live, awaiting, done, old):
        queue.add(post)
    state.record_published(done, "telegram", now=NOW, day=cfg.local_day(NOW))
    state.bump_daily("telegram", "published", cfg.local_day(NOW))
    state.record_published(old, "telegram", now=NOW - __import__("datetime").timedelta(days=30))
    state.record_health("telegram", {"ok": True, "message": "ok", "latency_ms": 5}, NOW)
    state.record_health("bale", {"ok": False, "error_kind": "geo_blocked", "message": "blocked from runner", "latency_ms": 0}, NOW)
    state.set_paused(True, "bale", now=NOW)
    state.add_note("یادداشت آزمایشی", source="admin", now=NOW)
    state.record_command("cmd_1", "note", True, "ثبت شد", now=NOW)
    state.record_platform_event("bale", "geo_blocked", "geo blocked", NOW)
    state.record_sources_day(cfg.local_day(NOW), [{"source": "hn", "status": "ok", "items": 4}])
    state.data["trending"] = {"day": cfg.local_day(NOW), "updated_at": to_iso(NOW), "topics": [{"topic": "openai", "score": 7.0}]}
    state.record_owner_input(text="ایدهٔ آزمایشی", kind="idea", post_id="p_owner", language="fa", now=NOW)
    state.add_proposed_angles([{
        "id": "prop_demo", "label": "زاویهٔ آزمایشی", "lang": "fa", "type_hint": "news",
        "text": "متن", "origin": "source", "source_url": "https://news.example/item", "created_at": to_iso(NOW),
    }])
    state.record_platform_usage("x", "2026-12", posts=2, requests=4, now=NOW)
    state.save()
    queue.save()

    kb = ToolsKB.load(cfg.path("tools"))
    kb.verify("gemini", access_status="vpn", note="با VPN", now=NOW, by="test")
    (cfg.path("assisted_dir") / "asst_bale_p_x.json").write_text(json.dumps({
        "id": "asst_bale_p_x", "platform": "bale", "post_id": "p_x", "text": "متن", "created_at": to_iso(NOW),
    }, ensure_ascii=False), encoding="utf-8")
    (cfg.path("reports_dir") / "2026-12-17.json").write_text(json.dumps({"date": "2026-12-17", "ok": True}), encoding="utf-8")
    return project, cfg, state, queue


class PayloadTests(unittest.TestCase):
    def test_payload_structure_and_no_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(
            ADMIN_BOT_TOKEN="888888:super-secret-admin-token",
            TELEGRAM_BOT_TOKEN="999999:super-secret-telegram-token",
            BALE_BOT_TOKEN="777777:super-secret-bale-token",
            DASHBOARD_PASSPHRASE="my-dashboard-passphrase-123",
        ):
            project, cfg, state, queue = _project_with_data(tmp)
            summary = config_summary(cfg)
            payload = build_dashboard_payload(cfg, state, queue, now=NOW)
            dumped = json.dumps(payload, ensure_ascii=False)
            for secret in ("super-secret", "my-dashboard-passphrase-123"):
                self.assertNotIn(secret, dumped)
            self.assertEqual(payload["generated_at"], to_iso(NOW))
            self.assertEqual(payload["today"], cfg.local_day(NOW))
            self.assertEqual(payload["schema_version"], 1)

            overview = payload["overview"]
            self.assertFalse(overview["paused"])
            self.assertEqual(overview["counts"]["awaiting_approval"], 1)
            self.assertEqual(overview["today"]["published"], {"telegram": 1})
            platforms = {item["name"]: item for item in overview["platforms"]}
            self.assertTrue(platforms["telegram"]["health"]["ok"])
            self.assertTrue(platforms["bale"]["geo_blocked"])
            self.assertTrue(platforms["bale"]["paused"])
            self.assertEqual(platforms["bale"]["health"]["status"], "geo_blocked")
            self.assertTrue(platforms["telegram"]["adapter_available"])
            self.assertEqual(platforms["telegram"]["next"]["post_id"], "p_live_1")

            post_by_id = {post["id"]: post for post in payload["posts"]}
            self.assertIn("p_live_1", post_by_id)
            self.assertIn("p_await_1", post_by_id)
            self.assertIn("p_done_1", post_by_id)
            self.assertNotIn("p_old_1", post_by_id)  # older than history_days
            self.assertEqual(post_by_id["p_live_1"]["status"], "queued")
            self.assertTrue(post_by_id["p_live_1"]["is_live"])
            self.assertIn("scheduled_local", post_by_id["p_live_1"])
            self.assertEqual(payload["posts"][0]["id"], "p_live_1")  # live posts come first

            tools = {tool["id"]: tool for tool in payload["tools"]["tools"]}
            self.assertTrue(tools["gemini"]["fresh"])
            self.assertTrue(tools["gemini"]["access_verified"])
            self.assertTrue(tools["chatgpt"]["stale"])
            self.assertFalse(tools["chatgpt"]["fresh"])

            self.assertEqual(payload["notes"][-1]["text"], "یادداشت آزمایشی")
            self.assertEqual(payload["command_log"][-1]["action"], "note")
            self.assertTrue(any(event["kind"] == "geo_blocked" for event in payload["platform_events"]))
            self.assertEqual(payload["assisted_packs"][0]["id"], "asst_bale_p_x")
            self.assertEqual(payload["reports"][0]["date"], "2026-12-17")
            self.assertIn("hn", payload["sources"]["health"])
            self.assertGreaterEqual(len(payload["angles"]["angles"]), 100)
            self.assertEqual(summary["editorial"]["angles_count"], len(payload["angles"]["angles"]))
            self.assertTrue(summary["editorial"]["persona_configured"])
            self.assertIn("enabled", summary["sources"])
            self.assertIn("feeds_configured", summary["sources"])
            self.assertFalse(payload["sources"]["health"]["hn"]["status"] != "ok")
            self.assertEqual(payload["sources"]["trending"]["topics"][0]["topic"], "openai")
            self.assertEqual(payload["owner_inputs"][-1]["post_id"], "p_owner")
            self.assertEqual(payload["angles"]["proposed"][0]["id"], "prop_demo")
            self.assertEqual(payload["platform_usage"]["x"]["2026-12"]["posts"], 2)
            self.assertGreaterEqual(len(summary["sources"]["feeds"]), 2)
            self.assertEqual(summary["limits"]["x_monthly_post_limit"], 450)
            self.assertIn("llm", payload["overview"])
            self.assertIn("plan", payload["overview"])
            self.assertIn("editor_log", payload)

            self.assertEqual(payload["config_summary"]["project"]["name"], "Lumina")
            self.assertEqual(payload["config_summary"]["approval"]["mode"], "auto")
            self.assertTrue(payload["config_summary"]["admin"]["token_configured"])
            self.assertEqual(summary["platforms"][0]["name"], "telegram")

    def test_config_summary_readonly_and_token_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env():
            project = TempProject(tmp)
            summary = config_summary(project.cfg)
            self.assertFalse(summary["admin"]["token_configured"])
            self.assertTrue(summary["admin"]["chat_id_configured"])
            self.assertEqual(summary["platforms"][0]["name"], "telegram")
            self.assertFalse(any(p["name"] == "bale" and p["enabled"] for p in summary["platforms"]))
            self.assertEqual(summary["limits"]["max_posts_per_run"], 4)


class EncryptionTests(unittest.TestCase):
    def test_encrypt_decrypt_roundtrip(self) -> None:
        payload = {"hello": "سلام دنیا", "nested": {"a": [1, 2, 3]}, "generated_at": to_iso(NOW)}
        envelope = encrypt_bundle(payload, "رمز-عبور-قوی", iterations=10000, now=NOW)
        self.assertEqual(envelope["v"], 1)
        self.assertEqual(envelope["kdf"], "PBKDF2-SHA256")
        self.assertEqual(envelope["iterations"], 10000)
        self.assertEqual(envelope["generated_at"], to_iso(NOW))
        for key in ("salt", "iv", "ciphertext"):
            self.assertIsInstance(envelope[key], str)
        self.assertNotIn("سلام", json.dumps(envelope, ensure_ascii=False))
        self.assertNotIn("hello", json.dumps(envelope, ensure_ascii=False))
        # fresh salt/iv on every call
        envelope2 = encrypt_bundle(payload, "رمز-عبور-قوی", iterations=10000, now=NOW)
        self.assertNotEqual(envelope["ciphertext"], envelope2["ciphertext"])
        self.assertEqual(decrypt_bundle(envelope, "رمز-عبور-قوی"), payload)
        self.assertEqual(decrypt_bundle(envelope2, "رمز-عبور-قوی"), payload)

    def test_wrong_passphrase_and_malformed(self) -> None:
        envelope = encrypt_bundle({"x": 1}, "correct", iterations=10000, now=NOW)
        with self.assertRaises(ConfigError):
            decrypt_bundle(envelope, "wrong")
        tampered = dict(envelope)
        ct = tampered["ciphertext"]
        tampered["ciphertext"] = ct[:-4] + ("AAAA" if not ct.endswith("AAAA") else "BBBB")
        with self.assertRaises(ConfigError):
            decrypt_bundle(tampered, "correct")
        with self.assertRaises(ConfigError):
            decrypt_bundle({**envelope, "v": 99}, "correct")
        with self.assertRaises(ConfigError):
            decrypt_bundle({**envelope, "kdf": "scrypt"}, "correct")
        with self.assertRaises(ConfigError):
            decrypt_bundle({"v": 1, "kdf": "PBKDF2-SHA256"}, "correct")
        with self.assertRaises(ConfigError):
            decrypt_bundle("not-a-dict", "correct")  # type: ignore[arg-type]

    def test_encrypt_argument_validation(self) -> None:
        with self.assertRaises(ConfigError):
            encrypt_bundle({"a": 1}, "")
        with self.assertRaises(ConfigError):
            encrypt_bundle({"a": 1}, "x", iterations=100)
        # default iterations used when None
        envelope = encrypt_bundle({"a": 1}, "x", iterations=10000, now=NOW)
        self.assertEqual(decrypt_bundle(envelope, "x"), {"a": 1})


class ExportTests(unittest.TestCase):
    def test_static_only_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(GITHUB_REPOSITORY="env-owner/env-repo"):
            project = TempProject(tmp, extra={"dashboard": {"repo": "", "branch": "main"}})
            out = Path(tmp) / "site_static"
            result = export_dashboard(project.cfg, out_dir=out, static_only=True)
            self.assertTrue(result["static_only"])
            self.assertEqual(result["repo"], "env-owner/env-repo")
            self.assertIn("index.html", result["files"])
            self.assertIn("config.json", result["files"])
            for name in STATIC_FILES:
                self.assertEqual((out / name).read_bytes(), (PROJECT_ROOT / "dashboard" / name).read_bytes())
            self.assertTrue((out / ".nojekyll").exists())
            self.assertFalse((out / "data" / "lumina.enc.json").exists())
            config = json.loads((out / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(config, {
                "repo": "env-owner/env-repo",
                "branch": "main",
                "bundle": "data/lumina.enc.json",
                "commands_dir": "data/commands",
            })

    def test_full_export_requires_passphrase_and_roundtrips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env():
            project, cfg, _, _ = _project_with_data(tmp)
            out = Path(tmp) / "docs_out"
            with self.assertRaises(ConfigError):
                export_dashboard(cfg, out_dir=out, now=NOW)
            # static files were copied before the failure; no bundle written
            self.assertFalse((out / "data" / "lumina.enc.json").exists())

        with tempfile.TemporaryDirectory() as tmp, env(DASHBOARD_PASSPHRASE="env-pass-123"):
            project, cfg, _, _ = _project_with_data(tmp)
            out = Path(tmp) / "docs_out"
            result = export_dashboard(cfg, out_dir=out, now=NOW)
            self.assertFalse(result["static_only"])
            self.assertEqual(result["iterations"], 10000)
            self.assertEqual(result["repo"], "owner/lumina")
            bundle_path = out / "data" / "lumina.enc.json"
            self.assertTrue(bundle_path.exists())
            self.assertEqual(result["bundle"], str(bundle_path))
            envelope = json.loads(bundle_path.read_text(encoding="utf-8"))
            self.assertEqual(envelope["iterations"], 10000)
            payload = decrypt_bundle(envelope, "env-pass-123")
            self.assertEqual(payload["generated_at"], to_iso(NOW))
            self.assertIn("posts", payload)
            self.assertIn("config_summary", payload)
            self.assertEqual(result["posts"], len(payload["posts"]))
            config = json.loads((out / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(config["repo"], "owner/lumina")
            # explicit argument wins over env
            out2 = Path(tmp) / "docs_out2"
            export_dashboard(cfg, out_dir=out2, passphrase="arg-pass-456", now=NOW)
            envelope2 = json.loads((out2 / "data" / "lumina.enc.json").read_text(encoding="utf-8"))
            self.assertEqual(decrypt_bundle(envelope2, "arg-pass-456")["generated_at"], to_iso(NOW))
            with self.assertRaises(ConfigError):
                decrypt_bundle(envelope2, "env-pass-123")

    def test_missing_source_file_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp, extra={"paths": {"dashboard_src": str(Path(tmp) / "nope")}})
            with self.assertRaises(ConfigError):
                export_dashboard(project.cfg, out_dir=Path(tmp) / "out", static_only=True)


if __name__ == "__main__":
    unittest.main()
