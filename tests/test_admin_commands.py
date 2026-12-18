"""Admin bot service/router, transport and dashboard command processor tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bot.admin.router import (
    CommandParseError,
    build_command_request,
    handle_admin_update,
    parse_admin_command,
    poll_admin_updates,
)
from bot.admin.service import apply_admin_command
from bot.admin.texts import HELP_TEXT, UNKNOWN_COMMAND_FA
from bot.admin.transport import build_admin_client, send_admin_text
from bot.commands.processor import (
    prune_archive,
    process_commands,
    validate_command_file,
)
from bot.errors import FormatError
from bot.queue import QueueStore
from bot.state import StateStore
from bot.tools_kb import ToolsKB
from bot.utils import to_iso

from tests.helpers import NOW, FakeClient, TempProject, admin_update, both_platforms, env, make_post


def _prepare(tmp: str):
    project = TempProject(
        tmp,
        platforms=both_platforms(),
        extra={
            "content": {"approval": {"mode": "off"}},
            "channel": {"signature": ""},
        },
    )
    state = StateStore.load(project.cfg.path("state"))
    queue = QueueStore.load(project.cfg.path("queue"))
    return project, project.cfg, state, queue


def _add_sample(queue: QueueStore, *, status: str = "queued", platforms=("telegram", "bale"), pid: str = "p_20261217_test01"):
    post = make_post(pid, status=status, platforms=platforms)
    queue.add(post)
    return post


class ServiceTests(unittest.TestCase):
    def test_help_status_queue_platforms_preview(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, cfg, state, queue = _prepare(tmp)
            result = apply_admin_command("help", {}, cfg, state, queue, now=NOW)
            self.assertTrue(result.ok)
            self.assertEqual(result.message, HELP_TEXT)
            self.assertTrue(result.plain)

            result = apply_admin_command("status", {}, cfg, state, queue, now=NOW)
            self.assertTrue(result.ok)
            self.assertIn("وضعیت", result.message)
            self.assertIn("توقف کلی: خیر", result.message)

            result = apply_admin_command("queue", {}, cfg, state, queue, now=NOW)
            self.assertTrue(result.ok)
            self.assertIn("صف خالی", result.message)

            _add_sample(queue)
            result = apply_admin_command("queue", {}, cfg, state, queue, now=NOW)
            self.assertIn("p_20261217_test01", result.message)

            result = apply_admin_command("platforms", {}, cfg, state, queue, now=NOW)
            self.assertTrue(result.ok)
            self.assertIn("telegram", result.message)
            self.assertIn("bale", result.message)
            self.assertIn("ربات ادمین: telegram", result.message)

            result = apply_admin_command("preview", {"post_id": "p_20261217_test01"}, cfg, state, queue, now=NOW)
            self.assertTrue(result.ok)
            self.assertTrue(result.plain)
            self.assertIn("پیش‌نمایش", result.message)
            self.assertIn("متن تست پست لومینا", result.message)
            # platform-specific preview and errors
            result = apply_admin_command("preview", {"post_id": "p_2026", "platform": "bale"}, cfg, state, queue, now=NOW)
            self.assertTrue(result.ok)
            self.assertIn("bale", result.message)
            self.assertFalse(apply_admin_command("preview", {"post_id": "missing"}, cfg, state, queue, now=NOW).ok)
            self.assertFalse(apply_admin_command("preview", {"post_id": "p_20261217_test01", "platform": "eitaa"}, cfg, state, queue, now=NOW).ok)
            self.assertFalse(apply_admin_command("preview", {}, cfg, state, queue, now=NOW).ok)

    def test_owner_input_commands_create_awaiting_posts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env():
            project = TempProject(
                tmp,
                platforms=both_platforms(),
                extra={
                    "content": {"approval": {"mode": "off"}, "owner": {"polish": False}},
                    "media": {"enabled": False},
                    "channel": {"signature": ""},
                },
            )
            cfg = project.cfg
            state = StateStore.load(cfg.path("state"))
            queue = QueueStore.load(cfg.path("queue"))
            result = apply_admin_command(
                "idea", {"text": "ایدهٔ کوتاه برای معلمان با ChatGPT"}, cfg, state, queue, now=NOW,
            )
            self.assertTrue(result.ok, result.message)
            self.assertIn("در انتظار تأیید", result.message)
            self.assertIn("queue", result.changed)
            self.assertIn("state", result.changed)
            self.assertEqual(len(queue.posts), 1)
            post = queue.posts[0]
            self.assertEqual(post.origin, "owner")
            self.assertTrue(post.variants)
            self.assertTrue(all(v.status == "awaiting_approval" for v in post.variants.values()))
            self.assertEqual(state.data["owner_inputs"][-1]["post_id"], post.id)
            self.assertEqual(state.data["owner_inputs"][-1]["kind"], "idea")

            result = apply_admin_command(
                "test", {"text": "Owner test note about ChatGPT for teachers"}, cfg, state, queue, now=NOW,
            )
            self.assertTrue(result.ok, result.message)
            self.assertIn("آزمایشی", result.message)
            self.assertEqual(len(queue.posts), 2)
            test_post = queue.find(queue.posts[-1].id)
            self.assertEqual(test_post.origin, "owner")
            self.assertEqual(state.data["owner_inputs"][-1]["kind"], "test")

            bad = apply_admin_command("idea", {"text": ""}, cfg, state, queue, now=NOW)
            self.assertFalse(bad.ok)

    def test_unknown_command_and_never_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, cfg, state, queue = _prepare(tmp)
            result = apply_admin_command("nonsense", {}, cfg, state, queue, now=NOW)
            self.assertFalse(result.ok)
            self.assertEqual(result.message, UNKNOWN_COMMAND_FA)

    def test_pause_resume_global_and_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, cfg, state, queue = _prepare(tmp)
            r = apply_admin_command("pause", {}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertIn("state", r.changed)
            self.assertTrue(state.paused)
            self.assertIn("توقف", apply_admin_command("pause", {}, cfg, state, queue, now=NOW).message)
            r = apply_admin_command("pause", {"platform": "bale"}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertTrue(state.is_platform_paused("bale"))
            r = apply_admin_command("resume", {"platform": "bale"}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertFalse(state.is_platform_paused("bale"))
            self.assertTrue(state.is_paused("telegram"))  # global pause still active
            self.assertFalse(state.is_platform_paused("telegram"))
            r = apply_admin_command("resume", {}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertFalse(state.paused)
            bad = apply_admin_command("pause", {"platform": "myspace"}, cfg, state, queue, now=NOW)
            self.assertFalse(bad.ok)
            self.assertIn("شناخته‌شده", bad.message)

    def test_note_skip_reject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, cfg, state, queue = _prepare(tmp)
            self.assertFalse(apply_admin_command("note", {"text": "  "}, cfg, state, queue, now=NOW).ok)
            r = apply_admin_command("note", {"text": "کمتر خبر"}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertEqual(state.recent_notes()[0]["text"], "کمتر خبر")
            self.assertEqual(state.recent_notes()[0]["source"], "admin")

            post = _add_sample(queue, pid="p_skip_1")
            r = apply_admin_command("skip", {"post_id": "p_skip_1", "platform": "telegram", "reason": "old"}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertEqual(post.variants["telegram"].status, "skipped")
            self.assertEqual(post.variants["bale"].status, "queued")
            self.assertEqual(state.daily_counts(cfg.local_day(NOW))["skipped"], {"telegram": 1})
            # second skip without platform removes the remaining variant
            r = apply_admin_command("skip", {"post_id": "p_skip_1"}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertEqual(post.variants["bale"].status, "skipped")
            self.assertFalse(apply_admin_command("skip", {"post_id": "p_skip_1"}, cfg, state, queue, now=NOW).ok)
            self.assertFalse(apply_admin_command("skip", {"post_id": "p_skip_1", "platform": "x"}, cfg, state, queue, now=NOW).ok)

            post2 = _add_sample(queue, status="awaiting_approval", pid="p_reject_1")
            r = apply_admin_command("reject", {"post_id": "p_reject_1", "platform": "bale"}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertEqual(post2.variants["bale"].status, "skipped")
            self.assertEqual(post2.variants["telegram"].status, "awaiting_approval")
            self.assertFalse(apply_admin_command("reject", {"post_id": "missing"}, cfg, state, queue, now=NOW).ok)

    def test_now_ok_edit_pin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, cfg, state, queue = _prepare(tmp)
            post = _add_sample(queue, status="awaiting_approval", pid="p_actions_1")
            r = apply_admin_command("now", {"post_id": "p_actions_1"}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertEqual(post.variants["telegram"].status, "queued")
            self.assertEqual(post.variants["telegram"].scheduled_at, to_iso(NOW))
            # nothing due for now? ok should fail since no awaiting approval remain
            self.assertFalse(apply_admin_command("ok", {"post_id": "p_actions_1"}, cfg, state, queue, now=NOW).ok)

            post2 = _add_sample(queue, status="awaiting_approval", pid="p_actions_2")
            r = apply_admin_command("ok", {"post_id": "p_actions_2"}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertEqual(post2.variants["telegram"].status, "queued")
            self.assertEqual(post2.variants["telegram"].approved_by, "admin")
            self.assertFalse(apply_admin_command("ok", {"post_id": "p_actions_2"}, cfg, state, queue, now=NOW).ok)

            self.assertFalse(apply_admin_command("edit", {"post_id": "p_actions_2", "text": ""}, cfg, state, queue, now=NOW).ok)
            r = apply_admin_command("edit", {"post_id": "p_actions_2", "text": "خط اول\n\nخط دوم"}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertEqual(len(post2.body_blocks), 2)
            r = apply_admin_command("edit", {"post_id": "p_actions_2", "platform": "bale", "text": "فقط بله"}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertEqual(post2.variants["bale"].text, "فقط بله")
            self.assertFalse(apply_admin_command("edit", {"post_id": "p_actions_2", "platform": "x", "text": "x"}, cfg, state, queue, now=NOW).ok)

            r = apply_admin_command("pin", {"post_id": "p_actions_2"}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertEqual(post2.priority, 100)
            self.assertFalse(apply_admin_command("pin", {"post_id": "missing"}, cfg, state, queue, now=NOW).ok)

            # needs_image variant is counted by /now but not scheduled
            p3 = _add_sample(queue, status="needs_image", pid="p_img_1", platforms=("telegram",))
            r = apply_admin_command("now", {"post_id": "p_img_1"}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertIn("نیاز به عکس", r.message)
            self.assertEqual(p3.variants["telegram"].status, "needs_image")

    def test_reschedule_and_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, cfg, state, queue = _prepare(tmp)
            post = _add_sample(queue, pid="p_resched_1")
            r = apply_admin_command("reschedule", {"post_id": "p_resched_1", "at": "2026-12-18 18:30", "platform": "bale"}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertIn("18:30", r.message)
            self.assertEqual(post.variants["telegram"].scheduled_at, to_iso(NOW - __import__("datetime").timedelta(minutes=1)))
            self.assertFalse(apply_admin_command("reschedule", {"post_id": "p_resched_1", "at": "not-a-date"}, cfg, state, queue, now=NOW).ok)
            self.assertFalse(apply_admin_command("reschedule", {"post_id": "p_resched_1"}, cfg, state, queue, now=NOW).ok)
            # ISO input also works
            r = apply_admin_command("reschedule", {"post_id": "p_resched_1", "at": "2026-12-19T10:00:00+00:00"}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)

            r = apply_admin_command("verify", {"tool_id": "chatgpt", "status": "vpn", "note": "نیاز به فیلترشکن"}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertIn("ChatGPT", r.message)
            self.assertIn("tools", r.changed)
            tool = ToolsKB.load(project.cfg.path("tools")).find("chatgpt")
            self.assertTrue(tool["verified"])
            self.assertEqual(tool["access_iran"], "vpn")
            self.assertIn("chatgpt", state.data["tool_checks"])
            self.assertFalse(apply_admin_command("verify", {"tool_id": "chatgpt", "status": "maybe"}, cfg, state, queue, now=NOW).ok)
            self.assertFalse(apply_admin_command("verify", {"tool_id": "unknown-tool"}, cfg, state, queue, now=NOW).ok)
            self.assertFalse(apply_admin_command("verify", {}, cfg, state, queue, now=NOW).ok)
            # verify without status leaves access unknown but marks verified
            r = apply_admin_command("verify_tool", {"tool_id": "claude"}, cfg, state, queue, now=NOW)
            self.assertTrue(r.ok)
            self.assertTrue(ToolsKB.load(project.cfg.path("tools")).find("claude")["verified"])


class ParserTests(unittest.TestCase):
    def test_parse_admin_command(self) -> None:
        self.assertEqual(parse_admin_command("/skip@LuminaBot p_1 bale", "LuminaBot"), ("skip", "p_1 bale"))
        self.assertIsNone(parse_admin_command("/skip@OtherBot p_1", "LuminaBot"))
        self.assertEqual(parse_admin_command("/skip@OtherBot p_1", ""), ("skip", "p_1"))
        self.assertEqual(parse_admin_command("/START"), ("help", ""))
        self.assertEqual(parse_admin_command("/approve p_1"), ("ok", "p_1"))
        self.assertEqual(parse_admin_command("/rm p_1"), ("skip", "p_1"))
        self.assertEqual(parse_admin_command("/queue"), ("queue", ""))
        self.assertEqual(parse_admin_command("#idea یک ایدهٔ کوتاه"), ("idea", "یک ایدهٔ کوتاه"))
        self.assertEqual(parse_admin_command("#TEST test message"), ("test", "test message"))
        self.assertEqual(parse_admin_command("#note یادداشت"), ("note", "یادداشت"))
        self.assertEqual(parse_admin_command("/idea@LuminaBot ایده"), ("idea", "ایده"))
        self.assertEqual(parse_admin_command("/test ایدهٔ آزمایشی"), ("test", "ایدهٔ آزمایشی"))
        self.assertIsNone(parse_admin_command("#unknown چیزی"))
        self.assertIsNone(parse_admin_command("hello"))
        self.assertIsNone(parse_admin_command("/"))
        self.assertIsNone(parse_admin_command("/bad-cmd"))
        self.assertIsNone(parse_admin_command(""))

    def test_build_command_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, cfg, _, _ = _prepare(tmp)
            self.assertEqual(build_command_request("help", "", cfg), ("help", {}))
            self.assertEqual(build_command_request("pause", "bale", cfg), ("pause", {"platform": "bale"}))
            self.assertEqual(build_command_request("pause", "", cfg), ("pause", {"platform": None}))
            action, params = build_command_request("edit", "p_1 متن چند کلمه‌ای", cfg)
            self.assertEqual(action, "edit")
            self.assertEqual(params, {"post_id": "p_1", "text": "متن چند کلمه‌ای"})
            action, params = build_command_request("skip", "p_1 bale خیلی قدیمی", cfg)
            self.assertEqual(params["platform"], "bale")
            self.assertIn("خیلی قدیمی", params["reason"])
            action, params = build_command_request("now", "p_1", cfg)
            self.assertEqual(params, {"post_id": "p_1"})
            action, params = build_command_request("note", "کمتر خبر", cfg)
            self.assertEqual(params, {"text": "کمتر خبر"})
            self.assertEqual(build_command_request("idea", "ایدهٔ من", cfg), ("idea", {"text": "ایدهٔ من", "kind": "idea"}))
            self.assertEqual(build_command_request("test", "متن آزمایشی", cfg), ("test", {"text": "متن آزمایشی", "kind": "test"}))
            action, params = build_command_request("reschedule", "p_1 2026-12-18 18:30", cfg)
            self.assertEqual(action, "reschedule")
            self.assertEqual(params["at"], "2026-12-18T15:00:00+00:00")
            action, params = build_command_request("verify", "chatgpt free", cfg)
            self.assertEqual((action, params), ("verify_tool", {"tool_id": "chatgpt", "status": "free"}))
            for cmd, args in (("edit", "p_1"), ("edit", ""), ("note", ""), ("idea", ""), ("test", ""), ("reschedule", "p_1"), ("reschedule", "p_1 bad"), ("verify", ""), ("verify", "chatgpt magic"), ("skip", "")):
                with self.assertRaises(CommandParseError):
                    build_command_request(cmd, args, cfg)


class RouterTests(unittest.TestCase):
    def test_handle_admin_update_auth_and_replies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, cfg, state, queue = _prepare(tmp)
            _add_sample(queue, pid="p_router_1")
            client = FakeClient(bot_username="LuminaBot")
            self.assertIsNone(handle_admin_update(cfg, state, queue, client, admin_update(1, "/pause", chat_id="555"), now=NOW))
            self.assertEqual(client.calls, [])
            self.assertIsNone(handle_admin_update(cfg, state, queue, client, admin_update(2, "سلام"), now=NOW))
            self.assertEqual(client.calls, [])

            result = handle_admin_update(cfg, state, queue, client, admin_update(3, "/pause@LuminaBot bale", chat_id=999), now=NOW)
            self.assertIsNotNone(result)
            self.assertTrue(result.ok)
            self.assertTrue(state.is_platform_paused("bale"))
            sent = client.payloads("sendMessage")
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["chat_id"], "999")
            self.assertIn("parse_mode", sent[0])

            # parse error still answers the admin
            result = handle_admin_update(cfg, state, queue, client, admin_update(4, "/edit p_router_1", chat_id="999"), now=NOW)
            self.assertFalse(result.ok)
            self.assertEqual(len(client.payloads("sendMessage")), 2)

            # /preview goes out as plain text
            result = handle_admin_update(cfg, state, queue, client, admin_update(5, "/preview p_router_1", chat_id="999"), now=NOW)
            self.assertTrue(result.plain)
            self.assertNotIn("parse_mode", client.payloads("sendMessage")[-1])

            # allowed_user_ids filter
            project2 = TempProject(tmp + "_users", platforms=both_platforms(), extra={"admin": {"chat_id": "999", "allowed_user_ids": ["42"]}})
            state2 = StateStore(project2.cfg.path("state"))
            queue2 = QueueStore(project2.cfg.path("queue"))
            c2 = FakeClient()
            self.assertIsNone(handle_admin_update(project2.cfg, state2, queue2, c2, admin_update(1, "/note hi", chat_id="999", user_id=777), now=NOW))
            self.assertIsNotNone(handle_admin_update(project2.cfg, state2, queue2, c2, admin_update(2, "/note hi", chat_id="999", user_id=42), now=NOW))

    def test_hash_owner_commands_route_to_service(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env():
            project = TempProject(
                tmp,
                platforms=both_platforms(),
                extra={"content": {"owner": {"polish": False}}, "media": {"enabled": False}},
            )
            cfg = project.cfg
            state = StateStore.load(cfg.path("state"))
            queue = QueueStore.load(cfg.path("queue"))
            client = FakeClient(bot_username="LuminaBot")
            result = handle_admin_update(
                cfg, state, queue, client,
                admin_update(1, "#idea ایده‌ای برای کلاس درس", chat_id="999"), now=NOW,
            )
            self.assertIsNotNone(result)
            self.assertTrue(result.ok, result.message)
            self.assertEqual(len(queue.posts), 1)
            self.assertEqual(queue.posts[0].origin, "owner")
            sent = client.payloads("sendMessage")
            self.assertEqual(len(sent), 1)
            self.assertIn("/ok", sent[0]["text"])
            self.assertIn(queue.posts[0].id, sent[0]["text"])

    def test_poll_admin_updates_offset_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, cfg, state, queue = _prepare(tmp)
            updates = [
                admin_update(10, "/help", chat_id="555"),
                admin_update(11, "/note سلام", chat_id="999"),
                {"update_id": 12, "edited_message": {"chat": {"id": 999}, "text": "/status"}},
            ]
            client = FakeClient(updates=updates)
            info = poll_admin_updates(cfg, state, queue, client, now=NOW)
            self.assertEqual(info["handled"], 1)
            self.assertEqual(info["ignored"], 2)
            self.assertEqual(info["offset"], 13)
            self.assertEqual(info["errors"], [])
            self.assertEqual(state.get_admin_offset(), 13)
            self.assertEqual(state.recent_notes()[0]["text"], "سلام")
            self.assertTrue(client.deleted_webhook)
            self.assertEqual(len(client.payloads("sendMessage")), 1)

            # Second poll sees nothing (offset advanced) and sends nothing new
            info2 = poll_admin_updates(cfg, state, queue, client, now=NOW)
            self.assertEqual(info2["handled"], 0)
            self.assertEqual(len(client.payloads("sendMessage")), 1)

            # Dry run never polls
            dry = poll_admin_updates(cfg, state, queue, FakeClient(updates=updates), dry_run=True, now=NOW)
            self.assertEqual(dry["handled"], 0)
            self.assertTrue(dry["errors"])

            # Missing client / chat id / network error never raise
            self.assertTrue(poll_admin_updates(cfg, state, queue, None, now=NOW)["errors"])
            project2 = TempProject(tmp + "_nochat", platforms=both_platforms(), extra={"admin": {"chat_id": ""}})
            self.assertTrue(poll_admin_updates(project2.cfg, state, queue, FakeClient(), now=NOW)["errors"])
            err_client = FakeClient(updates=__import__("bot.errors", fromlist=["TransientError"]).TransientError("network"))
            info3 = poll_admin_updates(cfg, state, queue, err_client, now=NOW)
            self.assertEqual(info3["handled"], 0)
            self.assertTrue(any("getUpdates failed" in e for e in info3["errors"]))

    def test_transport_fallback_and_client(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, cfg, state, queue = _prepare(tmp)
            client = FakeClient(responses={"sendMessage": [FormatError("can't parse entities"), {"message_id": 1}]})
            self.assertTrue(send_admin_text(cfg, client, "<b>سلام</b>"))
            payloads = client.payloads("sendMessage")
            self.assertEqual(len(payloads), 2)
            self.assertEqual(payloads[0]["parse_mode"], "HTML")
            self.assertNotIn("parse_mode", payloads[1])
            self.assertEqual(payloads[1]["text"], "سلام")
            # Hard failure returns False
            failing = FakeClient(responses={"sendMessage": FormatError("nope")})
            self.assertFalse(send_admin_text(cfg, failing, "<b>x</b>"))
            self.assertFalse(send_admin_text(cfg, None, "x"))
            self.assertFalse(send_admin_text(cfg, client, "x", dry_run=True))
            with env(ADMIN_BOT_TOKEN="123:xyz"):
                self.assertIsNotNone(build_admin_client(cfg))
            with env():
                self.assertIsNone(build_admin_client(cfg))


class ProcessorTests(unittest.TestCase):
    def _write(self, cfg, name: str, data) -> Path:
        path = cfg.path("commands_dir") / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def test_validate_command_file(self) -> None:
        ok, err = validate_command_file({"action": "note", "params": {"text": "hi"}}, "c.json")
        self.assertEqual(err, "")
        self.assertEqual(ok["action"], "note")
        self.assertEqual(ok["source"], "dashboard")
        ok, err = validate_command_file({"action": "note", "params": None}, "c2.json")
        self.assertEqual(ok["params"], {})
        for bad in ([], "x", {"params": {}}, {"action": "bogus"}, {"action": "note", "params": []}, {"action": "note", "created_at": "not-a-date"}):
            parsed, err = validate_command_file(bad, "bad.json")
            self.assertIsNone(parsed)
            self.assertTrue(err)
        long_text = "x" * 6000
        parsed, err = validate_command_file({"action": "note", "params": {"text": long_text}}, "long.json")
        self.assertEqual(len(parsed["params"]["text"]), 5000)

    def test_process_valid_invalid_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, cfg, state, queue = _prepare(tmp)
            _add_sample(queue, pid="p_cmd_1")
            self._write(cfg, "001_note.json", {"action": "note", "params": {"text": "از داشبورد"}, "id": "cmd_note_1", "created_at": to_iso(NOW)})
            self._write(cfg, "002_edit.json", {"action": "edit", "params": {"post_id": "p_cmd_1", "text": "متن داشبورد"}})
            self._write(cfg, "003_verify.json", {"action": "verify_tool", "params": {"tool_id": "gemini", "status": "free"}})
            self._write(cfg, "004_bad.json", "{broken json")
            self._write(cfg, "005_unknown.json", {"action": "explode", "params": {}})
            self._write(cfg, "006_missing.json", {"action": "skip", "params": {"post_id": "nope"}})

            results = process_commands(cfg, state, queue, now=NOW)
            self.assertEqual(len(results), 6)
            by_file = {r.file: r for r in results}
            self.assertTrue(by_file["001_note.json"].ok)
            self.assertTrue(by_file["002_edit.json"].ok)
            self.assertTrue(by_file["003_verify.json"].ok)
            self.assertFalse(by_file["004_bad.json"].ok)
            self.assertEqual(by_file["004_bad.json"].action, "invalid")
            self.assertFalse(by_file["005_unknown.json"].ok)
            self.assertEqual(by_file["005_unknown.json"].action, "invalid")
            self.assertFalse(by_file["006_missing.json"].ok)

            # originals removed, archives written with result attached
            self.assertEqual(list(cfg.path("commands_dir").glob("*.json")), [])
            archive = cfg.path("commands_archive")
            self.assertEqual(len(list(archive.glob("*.json"))), 6)
            archived = json.loads((archive / "001_note.json").read_text(encoding="utf-8"))
            self.assertTrue(archived["result"]["ok"])
            self.assertEqual(archived["action"], "note")
            self.assertEqual(archived["processed_at"], to_iso(NOW))
            self.assertIn("state", archived["result"]["changed"])
            self.assertTrue(json.loads((archive / "002_edit.json").read_text(encoding="utf-8"))["result"]["ok"])

            # side effects
            self.assertEqual(state.recent_notes()[0]["text"], "از داشبورد")
            self.assertEqual(queue.find("p_cmd_1").body_blocks[0]["text"], "متن داشبورد")
            self.assertTrue(ToolsKB.load(cfg.path("tools")).find("gemini")["verified"])
            self.assertEqual(len(state.data["dashboard_command_log"]), 6)
            self.assertEqual(state.data["dashboard_command_log"][0]["id"], "cmd_note_1")

            # dry run: nothing changes or moves
            self._write(cfg, "010_dry.json", {"action": "note", "params": {"text": "خشک"}})
            before_archive = set(p.name for p in archive.glob("*.json"))
            results = process_commands(cfg, state, queue, now=NOW, dry_run=True)
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0].ok)
            self.assertTrue((cfg.path("commands_dir") / "010_dry.json").exists())
            self.assertEqual(set(p.name for p in archive.glob("*.json")), before_archive)
            self.assertNotEqual(state.recent_notes()[0]["text"], "خشک")

    def test_prune_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp)
            for i in range(5):
                (archive / f"c{i}.json").write_text("{}", encoding="utf-8")
            self.assertEqual(prune_archive(archive, keep=2), 3)
            self.assertEqual(sorted(p.name for p in archive.glob("*.json")), ["c3.json", "c4.json"])
            self.assertEqual(prune_archive(Path(tmp) / "nope"), 0)


if __name__ == "__main__":
    unittest.main()
