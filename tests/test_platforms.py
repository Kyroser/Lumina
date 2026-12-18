"""Platform adapter tests: error classification, Bot API client, plan/send, assisted packs."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import requests

from bot.errors import (
    AuthError,
    FormatError,
    GeoBlockedError,
    PlatformConfigError,
    RateLimitedError,
    TransientError,
)
from bot.models import Post, Variant
from bot.platforms import PUBLISHERS, PLANNED_PLATFORMS, build_publisher, build_publishers
from bot.platforms.assisted import (
    build_pack,
    create_assisted_pack,
    load_packs,
    prune_packs,
)
from bot.platforms.bale import BalePublisher
from bot.platforms.botapi import BotApiClient, classify_http_error
from bot.platforms.telegram import TelegramPublisher
from bot.utils import parse_iso, to_iso

from tests.helpers import NOW, FakeClient, TempProject, env, make_post

GEO_SHARED = {"enabled": True, "status_codes": [403, 451], "keywords": []}
BALE_GEO = {
    "enabled": True,
    "status_codes": [403, 451],
    "keywords": ["geo", "region", "country", "blocked", "not available", "access denied", "forbidden", "cloudflare"],
    "connection_errors_are_geo": True,
    "non_json_forbidden_is_geo": True,
}


class FakeResponse:
    def __init__(self, status_code: int = 200, data=None, text: str | None = None) -> None:
        self.status_code = status_code
        if text is None:
            text = json.dumps(data if data is not None else {"ok": True, "result": {}})
        self.text = text
        self._data = data
        self._text = text

    def json(self):
        if self._data is not None:
            return self._data
        try:
            return json.loads(self._text)
        except ValueError:
            raise ValueError("no json")


class FakeSession:
    def __init__(self, responses) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict]] = []

    def post(self, url, json=None, data=None, files=None, timeout=None):  # noqa: A002
        self.calls.append((url, dict(json or data or {})))
        item = self.responses.pop(0) if self.responses else FakeResponse()
        if isinstance(item, BaseException):
            raise item
        return item


class ClassifyTests(unittest.TestCase):
    def test_json_429_rate_limit_with_retry_after(self) -> None:
        body = json.dumps({"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 7}})
        err = classify_http_error(429, body, GEO_SHARED, "telegram", "sendMessage")
        self.assertIsInstance(err, RateLimitedError)
        self.assertEqual(err.retry_after, 7)
        self.assertTrue(err.retryable)

    def test_json_400_format_error(self) -> None:
        body = json.dumps({"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities"})
        err = classify_http_error(400, body, GEO_SHARED, "telegram", "sendMessage")
        self.assertIsInstance(err, FormatError)
        self.assertFalse(err.retryable)

    def test_json_401_and_500(self) -> None:
        err = classify_http_error(401, '{"ok":false,"error_code":401,"description":"Unauthorized"}', GEO_SHARED, "telegram")
        self.assertIsInstance(err, AuthError)
        err = classify_http_error(500, '{"ok":false,"error_code":500,"description":"Internal"}', GEO_SHARED, "telegram")
        self.assertIsInstance(err, TransientError)
        self.assertTrue(err.retryable)
        err = classify_http_error(404, '{"ok":false,"error_code":404,"description":"Not Found"}', GEO_SHARED, "telegram")
        self.assertIsInstance(err, PlatformConfigError)

    def test_standard_403_is_auth_not_geo(self) -> None:
        body = json.dumps({"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"})
        err = classify_http_error(403, body, BALE_GEO, "bale", "sendMessage")
        self.assertIsInstance(err, AuthError)
        self.assertNotIsInstance(err, GeoBlockedError)

    def test_json_403_geo_keyword(self) -> None:
        body = json.dumps({"ok": False, "error_code": 403, "description": "Access denied for your country/region"})
        err = classify_http_error(403, body, BALE_GEO, "bale", "sendMessage")
        self.assertIsInstance(err, GeoBlockedError)

    def test_non_json_403_bale_is_geo_telegram_is_transient(self) -> None:
        html_body = "<html><body>Cloudflare: Forbidden</body></html>"
        err = classify_http_error(403, html_body, BALE_GEO, "bale", "sendMessage")
        self.assertIsInstance(err, GeoBlockedError)
        err = classify_http_error(403, html_body, GEO_SHARED, "telegram", "sendMessage")
        self.assertIsInstance(err, TransientError)
        # Even for Bale, a 400 HTML page is a format error, not geo.
        err = classify_http_error(400, html_body, BALE_GEO, "bale")
        self.assertIsInstance(err, FormatError)
        # 451 on Telegram (enabled, status code hit) but no keywords / non-JSON allowed -> format
        err = classify_http_error(451, html_body, GEO_SHARED, "telegram")
        self.assertIsInstance(err, FormatError)

    def test_plain_429_and_5xx(self) -> None:
        self.assertIsInstance(classify_http_error(429, "slow down", GEO_SHARED, "x"), RateLimitedError)
        self.assertIsInstance(classify_http_error(503, "unavailable", GEO_SHARED, "x"), TransientError)


class ClientTests(unittest.TestCase):
    def _client(self, session, *, dry_run=False, geo=None) -> BotApiClient:
        return BotApiClient(
            "https://api.example.test/bot",
            "TOKEN",
            label="test",
            dry_run=dry_run,
            geo_block=geo or GEO_SHARED,
            max_attempts=2,
            base_delay=0.0,
            max_delay=0.0,
            session=session,
        )

    def test_call_success_and_retries_transient(self) -> None:
        session = FakeSession([
            FakeResponse(500, {"ok": False, "error_code": 500, "description": "boom"}),
            FakeResponse(200, {"ok": True, "result": {"message_id": 9}}),
        ])
        client = self._client(session)
        result = client.call("sendMessage", {"chat_id": "1", "text": "hi"})
        self.assertEqual(result, {"message_id": 9})
        self.assertEqual(len(session.calls), 2)
        self.assertTrue(session.calls[0][0].startswith("https://api.example.test/botTOKEN/sendMessage"))
        # no secrets in error message on auth failure
        session2 = FakeSession([FakeResponse(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})])
        with self.assertRaises(AuthError) as ctx:
            self._client(session2).call("sendMessage", {"chat_id": "1"})
        self.assertNotIn("TOKEN", str(ctx.exception))
        self.assertEqual(len(session2.calls), 1)  # auth is not retried

    def test_network_error_classification(self) -> None:
        with self.assertRaises(TransientError):
            self._client(FakeSession([requests.exceptions.ConnectionError("down")])).call("sendMessage", {}, retry=False)
        with self.assertRaises(GeoBlockedError):
            self._client(
                FakeSession([requests.exceptions.ConnectionError("down")]),
                geo={**BALE_GEO, "connection_errors_are_geo": True},
            ).call("sendMessage", {}, retry=False)

    def test_dry_run_makes_no_http_calls(self) -> None:
        session = FakeSession([])
        client = self._client(session, dry_run=True)
        self.assertEqual(client.call("getUpdates", {"offset": 0, "limit": 10}), [])
        self.assertEqual(client.call("sendMessage", {"chat_id": "@c"})["message_id"], 0)
        self.assertIn("username", client.call("getMe", {}))
        self.assertEqual(session.calls, [])

    def test_invalid_method_and_missing_config(self) -> None:
        client = self._client(FakeSession([]))
        with self.assertRaises(PlatformConfigError):
            client.call("bad method!", {})
        client2 = BotApiClient("https://api.example.test/bot", "", session=FakeSession([]))
        with self.assertRaises(PlatformConfigError):
            client2.call("getMe", {})
        client3 = BotApiClient("ftp://bad", "T", session=FakeSession([]))
        with self.assertRaises(PlatformConfigError):
            client3.call("getMe", {})

    def test_get_updates_parses_list_and_messages_envelope(self) -> None:
        session = FakeSession([
            FakeResponse(200, {"ok": True, "result": [{"update_id": 1}, "junk"]}),
            FakeResponse(200, {"ok": True, "result": {"messages": [{"update_id": 2}]}}),
        ])
        client = self._client(session)
        self.assertEqual(client.get_updates(5, limit=10), [{"update_id": 1}])
        self.assertEqual(client.get_updates(5, limit=10), [{"update_id": 2}])
        self.assertEqual(session.calls[0][1]["offset"], 5)


class PublisherPlanTests(unittest.TestCase):
    def _publisher(self, cls=TelegramPublisher, *, extra=None, root: Path | None = None, dry_run=False, env_vars=None):
        platforms = {
            "telegram": {"enabled": True, "channel_id": "@chan", **(extra or {}).get("telegram", {})},
            "bale": {"enabled": True, "channel_id": "@balechan", **(extra or {}).get("bale", {})},
        }
        with env(**(env_vars if env_vars is not None else {"TELEGRAM_BOT_TOKEN": "123:abc", "BALE_BOT_TOKEN": "456:def"})):
            if root is None:
                with tempfile.TemporaryDirectory() as tmp:
                    project = TempProject(tmp, platforms=platforms)
                    pub = cls(project.cfg, dry_run=dry_run)
                    pub.test_root = project.root
                    return pub
            project = TempProject(root, platforms=platforms)
            pub = cls(project.cfg, dry_run=dry_run)
            pub.test_root = project.root
            return pub

    def test_registry_and_planned(self) -> None:
        self.assertEqual(set(PUBLISHERS), {"telegram", "bale", "eitaa", "rubika", "x", "instagram"})
        self.assertEqual(PLANNED_PLATFORMS, {})
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp, platforms={"telegram": {"enabled": True, "channel_id": "@c"}})
            with env(TELEGRAM_BOT_TOKEN="123:abc"):
                built = build_publishers(project.cfg)
                self.assertEqual(list(built), ["telegram"])
                self.assertEqual(built["telegram"].validate(), [])
            with self.assertRaises(Exception):
                build_publisher("myspace", project.cfg)

    def test_validation_missing_token_and_channel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env():
            project = TempProject(tmp, platforms={"telegram": {"enabled": True, "channel_id": ""}})
            pub = TelegramPublisher(project.cfg)
            problems = pub.validate()
            self.assertTrue(any("TELEGRAM_BOT_TOKEN" in p for p in problems))
            self.assertTrue(any("channel_id" in p for p in problems))
            self.assertEqual(pub.healthcheck()["error_kind"], "config")

    def test_long_text_is_split_under_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pub = TelegramPublisher(TempProject(tmp).cfg)
            pub.token = "t"
            pub.max_message_chars = 400
            post = make_post("p_long", platforms=("telegram",), body="\n\n".join(f"بند {i} " + "کلمه " * 40 for i in range(6)))
            plan = pub.format(post, post.variants["telegram"])
            self.assertGreater(len(plan.parts), 1)
            self.assertTrue(all(part["kind"] == "text" for part in plan.parts))
            self.assertTrue(any("split into" in w for w in plan.warnings))
            self.assertTrue(all(len(part["html"]) <= 400 for part in plan.parts))

    def test_photo_and_caption_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "pic.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n")
            pub = TelegramPublisher(TempProject(tmp).cfg)
            pub.token = "t"
            post = make_post("p_photo", platforms=("telegram",), body="متن کوتاه", media=[{"kind": "image", "path": str(img)}])
            plan = pub.format(post, post.variants["telegram"])
            self.assertEqual(plan.parts[0]["kind"], "photo")
            self.assertEqual(len(plan.parts), 1)  # caption fits
            # long body => photo with short caption + follow-up text
            post2 = make_post("p_photo_long", platforms=("telegram",), body="متن بلند " * 250, media=[{"kind": "image", "path": str(img)}])
            plan2 = pub.format(post2, post2.variants["telegram"])
            self.assertEqual([p["kind"] for p in plan2.parts], ["photo", "text"])
            self.assertTrue(plan2.parts[1]["reply_to_previous"])
            self.assertLessEqual(len(plan2.parts[0]["caption"]), 3000)
            self.assertTrue(plan2.parts[1]["html"].startswith("<b>"))
            # missing media file is skipped with warning; no media left -> text
            post3 = make_post("p_nomedia", platforms=("telegram",), media=[{"kind": "image", "path": str(Path(tmp) / "nope.png")}])
            plan3 = pub.format(post3, post3.variants["telegram"])
            self.assertTrue(any("missing" in w for w in plan3.warnings))
            self.assertEqual(plan3.parts[0]["kind"], "text")

    def test_album_and_bale_no_album(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            imgs = []
            for i in range(3):
                p = Path(tmp) / f"i{i}.png"
                p.write_bytes(b"\x89PNG\r\n\x1a\n")
                imgs.append({"kind": "image", "path": str(p)})
            post = make_post("p_album", platforms=("telegram", "bale"), body="کوتاه", media=imgs)
            tg = TelegramPublisher(TempProject(tmp).cfg)
            tg.token = "t"
            self.assertEqual(tg.format(post, post.variants["telegram"]).parts[0]["kind"], "album")
            self.assertEqual(len(tg.format(post, post.variants["telegram"]).parts[0]["media"]), 3)
            bale = BalePublisher(TempProject(tmp).cfg)
            bale.token = "t"
            bplan = bale.format(post, post.variants["bale"])
            self.assertEqual(bplan.parts[0]["kind"], "photo")
            self.assertTrue(any("album disabled" in w for w in bplan.warnings))

    def test_native_poll_telegram_and_text_poll_bale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = Post(
                id="p_poll",
                language="fa",
                title="نظرسنجی",
                body_blocks=[
                    {"kind": "paragraph", "text": "متن"},
                    {"kind": "poll", "question": "کدام؟", "options": ["اول", "دوم"]},
                ],
            )
            post.variants["telegram"] = Variant(platform="telegram", scheduled_at=to_iso(NOW))
            post.variants["bale"] = Variant(platform="bale", scheduled_at=to_iso(NOW))
            tg = TelegramPublisher(TempProject(tmp).cfg)
            tg.token = "t"
            tplan = tg.format(post, post.variants["telegram"])
            self.assertEqual(tplan.parts[-1]["kind"], "poll")
            self.assertNotIn("کدام؟", tplan.parts[0]["html"])
            bale = BalePublisher(TempProject(tmp).cfg)
            bale.token = "t"
            bplan = bale.format(post, post.variants["bale"])
            self.assertTrue(all(p["kind"] == "text" for p in bplan.parts))
            self.assertIn("📊 کدام؟", bplan.parts[0]["html"])
            self.assertIn("1. اول", bplan.parts[0]["html"])


class PublisherSendTests(unittest.TestCase):
    def _setup(self, tmp: str, cls=TelegramPublisher, *, dry_run=False, token="t"):
        platforms = {
            "telegram": {"enabled": True, "channel_id": "@chan"},
            "bale": {"enabled": True, "channel_id": "@balechan"},
        }
        with env(TELEGRAM_BOT_TOKEN=token, BALE_BOT_TOKEN=token):
            pub = cls(TempProject(tmp, platforms=platforms).cfg, dry_run=dry_run)
        pub.token = token
        return pub

    def test_send_text_and_html_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pub = self._setup(tmp)
            post = make_post("p_txt", platforms=("telegram",))
            fake = FakeClient(responses={"sendMessage": [
                FormatError("Bad Request: can't parse entities"),
                {"message_id": 11},
            ]})
            pub.client = fake
            result = pub.send(post, post.variants["telegram"])
            self.assertTrue(result.ok)
            self.assertEqual(result.external_id, "11")
            payloads = fake.payloads("sendMessage")
            self.assertEqual(len(payloads), 2)
            self.assertEqual(payloads[0]["parse_mode"], "HTML")
            self.assertEqual(payloads[0]["chat_id"], "@chan")
            self.assertNotIn("parse_mode", payloads[1])
            self.assertNotIn("<b>", payloads[1]["text"])
            self.assertIn("disable_web_page_preview", payloads[0])

    def test_send_photo_fallback_skips_duplicate_followup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "a.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n")
            pub = self._setup(tmp)
            post = make_post("p_fb", platforms=("telegram",), body="متن بلند " * 300, media=[{"kind": "image", "path": str(img)}])
            fake = FakeClient(responses={
                "sendPhoto": FormatError("photo rejected: PHOTO_INVALID"),
                "sendMessage": {"message_id": 21},
            })
            pub.client = fake
            result = pub.send(post, post.variants["telegram"])
            self.assertTrue(result.ok)
            self.assertTrue(result.meta.get("photo_fallback"))
            self.assertEqual(fake.methods().count("sendPhoto"), 1)
            self.assertEqual(fake.methods().count("sendMessage"), 1)
            self.assertEqual(result.meta["parts"], ["text_fallback"])

    def test_send_album_and_poll_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            imgs = []
            for i in range(2):
                p = Path(tmp) / f"p{i}.png"
                p.write_bytes(b"\x89PNG\r\n\x1a\n")
                imgs.append({"kind": "image", "path": str(p)})
            pub = self._setup(tmp)
            post = make_post("p_album_send", platforms=("telegram",), body="کوتاه", media=imgs)
            fake = FakeClient(responses={
                "sendMediaGroup": [{"message_id": 31}, {"message_id": 32}],
            })
            pub.client = fake
            result = pub.send(post, post.variants["telegram"])
            self.assertEqual(result.external_id, "31")
            self.assertEqual(result.meta["parts"], ["album"])
            media_payload = fake.payloads("sendMediaGroup")[0]
            entries = json.loads(media_payload["media"])
            self.assertEqual(len(entries), 2)
            self.assertIn("attach://photo0", entries[0]["media"])
            files_spec = [c[2] for c in fake.calls if c[0] == "sendMediaGroup"][0]
            self.assertEqual(set(files_spec), {"photo0", "photo1"})

            poll_post = Post(id="p_poll_send", language="fa", body_blocks=[{"kind": "poll", "question": "Q?", "options": ["A", "B"]}])
            poll_post.variants["telegram"] = Variant(platform="telegram", scheduled_at=to_iso(NOW))
            fake2 = FakeClient(responses={"sendPoll": {"message_id": 41}})
            pub.client = fake2
            res2 = pub.send(poll_post, poll_post.variants["telegram"])
            self.assertEqual([p["kind"] for p in [{"kind": k} for k in res2.meta["parts"]]], ["poll"])
            self.assertIn("sendPoll", fake2.methods())

            dry = self._setup(tmp, dry_run=True)
            dry.client = FakeClient()
            dr = dry.send(post, post.variants["telegram"])
            self.assertTrue(dr.ok)
            self.assertEqual(dr.external_id, "dry-run")
            self.assertEqual(dry.client.calls, [])

    def test_send_requires_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pub = self._setup(tmp, token="")
            pub.token = ""
            with self.assertRaises(PlatformConfigError):
                pub.send(make_post("p_noconf", platforms=("telegram",)), make_post("p_x", platforms=("telegram",)).variants["telegram"])

    def test_healthcheck_ok_and_non_admin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pub = self._setup(tmp)
            pub.client = FakeClient(responses={
                "getMe": {"id": 5, "username": "lumina_bot"},
                "getChat": {"id": -100, "title": "Lumina", "type": "channel"},
                "getChatMember": {"status": "administrator"},
            })
            result = pub.healthcheck()
            self.assertTrue(result["ok"])
            self.assertEqual(result["details"]["bot"], "lumina_bot")

            pub.client = FakeClient(responses={
                "getMe": {"id": 5, "username": "lumina_bot"},
                "getChat": {"id": -100, "title": "Lumina", "type": "channel"},
                "getChatMember": {"status": "member"},
            })
            bad = pub.healthcheck()
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["error_kind"], "auth")

            pub.client = FakeClient(responses={"getMe": GeoBlockedError("blocked")})
            geo = pub.healthcheck()
            self.assertFalse(geo["ok"])
            self.assertEqual(geo["error_kind"], "geo_blocked")


class AssistedTests(unittest.TestCase):
    def test_build_save_notify_and_prune(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp)
            post = make_post("p_asst", platforms=("bale",), media=[{"kind": "image", "url": "https://example.com/i.png", "alt": "x"}])
            variant = post.variants["bale"]
            pack = build_pack(project.cfg, post, variant, "bale", now=NOW, reason="geo blocked")
            self.assertEqual(pack["id"], "asst_bale_p_asst")
            self.assertIn("متن تست", pack["text"])
            self.assertEqual(pack["media"][0]["url"], "https://example.com/i.png")
            self.assertFalse(pack["notified"])
            admin = FakeClient()
            saved = create_assisted_pack(
                project.cfg, post, variant, "bale", now=NOW, reason="geo blocked", admin_client=admin, notify=True,
            )
            self.assertTrue(saved["notified"])
            self.assertEqual(admin.methods(), ["sendMessage"])
            payload = admin.payloads("sendMessage")[0]
            self.assertEqual(payload["chat_id"], "999")
            self.assertIn("آماده‌ی انتشار دستی", payload["text"])
            self.assertNotIn("parse_mode", payload)
            packs = load_packs(project.cfg)
            self.assertEqual(len(packs), 1)
            self.assertEqual(packs[0]["post_id"], "p_asst")
            # dry run creates nothing
            before = len(load_packs(project.cfg))
            dry = create_assisted_pack(project.cfg, post, variant, "bale", now=NOW, admin_client=admin, dry_run=True)
            self.assertFalse(dry["notified"])
            self.assertEqual(len(load_packs(project.cfg)), before)
            # prune
            directory = project.cfg.path("assisted_dir")
            for i in range(4):
                (directory / f"extra_{i}.json").write_text("{}", encoding="utf-8")
            removed = prune_packs(project.cfg, keep=2)
            self.assertEqual(removed, 3)
            self.assertEqual(len(list(directory.glob("*.json"))), 2)


if __name__ == "__main__":
    unittest.main()
