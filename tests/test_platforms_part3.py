"""Part 3 tests: X, Instagram, Eitaa, Rubika adapters, assisted mode and rules."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

from bot.dashboard import config_summary
from bot.errors import (
    AuthError,
    FormatError,
    GeoBlockedError,
    PartialSendError,
    PlatformConfigError,
    RateLimitedError,
    TransientError,
)
from bot.models import Post, Variant
from bot.platforms import PUBLISHERS, PLANNED_PLATFORMS, build_publishers
from bot.platforms.assisted import build_pack, load_packs
from bot.platforms.eitaa import EitaaPublisher
from bot.platforms.http import JsonHttpClient, classify_api_error
from bot.platforms.instagram import InstagramPublisher
from bot.platforms.rubika import RubikaClient, RubikaPublisher
from bot.platforms.rules import (
    format_instagram_caption,
    format_x_text,
    format_x_thread,
    media_public_url,
    normalize_platform,
    platform_accepts_language,
    platform_requires_media,
    x_weighted_len,
)
from bot.platforms.x import XPublisher
from bot.publish import run_publish
from bot.queue import QueueStore
from bot.state import StateStore
from bot.utils import to_iso

from tests.helpers import NOW, FakeClient, TempProject, env, make_post

GEO_ON = {
    "enabled": True,
    "status_codes": [403, 451],
    "keywords": ["geo", "country", "region", "blocked"],
    "connection_errors_are_geo": True,
    "non_json_forbidden_is_geo": True,
}


class JResp:
    def __init__(self, status_code: int = 200, data=None, text: str | None = None) -> None:
        self.status_code = status_code
        self._data = data
        if text is None:
            text = json.dumps(data if data is not None else {})
        self.text = text

    def json(self):
        if self._data is not None:
            return self._data
        return json.loads(self.text)


class JSession:
    """Fake session for JsonHttpClient (uses .request) and BotApiClient (.post)."""

    def __init__(self, responses) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    def _next(self):
        item = self.responses.pop(0) if self.responses else JResp(200, {})
        if isinstance(item, BaseException):
            raise item
        return item

    def request(self, method, url, params=None, data=None, json=None, headers=None, timeout=None):
        self.calls.append({
            "method": method, "url": url, "params": params, "data": data,
            "json": json, "headers": headers,
        })
        return self._next()

    def post(self, url, json=None, data=None, files=None, timeout=None):
        self.calls.append({"method": "POST", "url": url, "data": data, "json": json, "files": files})
        return self._next()


class RecordingClient:
    """Records .request() calls made by X / Instagram adapters."""

    def __init__(self, responses=None) -> None:
        self.responses = list(responses or [])
        self.calls: list[dict] = []

    def request(self, method, url, *, params=None, data=None, json_body=None, headers=None, retry=True, attempts=None, op=""):
        self.calls.append({
            "method": method, "url": url, "params": params, "data": data,
            "json": json_body, "headers": headers, "op": op,
        })
        item = self.responses.pop(0) if self.responses else {"id": "1"}
        if isinstance(item, BaseException):
            raise item
        return item


# ---------------------------------------------------------------------------
# Shared rules
# ---------------------------------------------------------------------------
class RulesTests(unittest.TestCase):
    def test_language_acceptance_from_focus_language(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp, platforms={
                "x": {"enabled": True, "focus_language": "en"},
                "instagram": {"enabled": True},
                "telegram": {"enabled": True, "focus_language": ["fa", "en"]},
                "bale": {"enabled": True, "focus_language": "fa,en"},
            })
            cfg = project.cfg
            self.assertTrue(platform_accepts_language(cfg, "x", "en"))
            self.assertFalse(platform_accepts_language(cfg, "twitter", "fa"))
            self.assertTrue(platform_accepts_language(cfg, "instagram", "fa"))
            self.assertTrue(platform_accepts_language(cfg, "telegram", "fa"))
            self.assertTrue(platform_accepts_language(cfg, "bale", "en"))
            self.assertFalse(platform_accepts_language(cfg, "bale", "ar"))
            self.assertEqual(normalize_platform("Twitter"), "x")
            self.assertEqual(normalize_platform("IG"), "instagram")
            self.assertTrue(platform_requires_media("instagram"))
            self.assertFalse(platform_requires_media("x"))

    def test_x_weighted_length_and_shortening_keeps_url(self) -> None:
        url = "https://example.com/some/very/long/path"
        self.assertEqual(x_weighted_len(f"look {url}"), len("look ") + 23)
        post = make_post("p_x_short", platforms=("x",), body="سلام دنیا")
        short, warnings = format_x_text(post, post.variants["x"], limit=280)
        self.assertEqual(warnings, [])
        self.assertIn("سلام دنیا", short)

        long_post = make_post(
            "p_x_long",
            platforms=("x",),
            title="A long English headline about AI tools",
            body=" ".join(["word"] * 160),
        )
        text, warnings = format_x_text(long_post, long_post.variants["x"], limit=280)
        self.assertLessEqual(x_weighted_len(text), 280)
        self.assertTrue(any("shortened" in w for w in warnings))
        self.assertIn("https://example.com/src", text)
        self.assertIn("…", text)

        bare = make_post("p_x_bare", platforms=("x",), body=" ".join(["token"] * 100))
        bare.source = {}
        bare.hashtags = []
        text2, warnings2 = format_x_text(bare, bare.variants["x"], limit=60)
        self.assertLessEqual(x_weighted_len(text2), 60)
        self.assertTrue(warnings2)

    def test_instagram_caption_rules(self) -> None:
        post = make_post("p_ig_long", platforms=("instagram",), body=" ".join(["کلمه"] * 200))
        caption, warnings = format_instagram_caption(post, post.variants["instagram"], limit=120)
        self.assertLessEqual(len(caption), 120)
        self.assertTrue(any("shortened" in w for w in warnings))

        linked = make_post("p_ig_link", platforms=("instagram",), body="متن کوتاه")
        _, link_warnings = format_instagram_caption(linked, linked.variants["instagram"])
        self.assertTrue(any("clickable" in w for w in link_warnings))

        hashtags_post = make_post("p_ig_tags", platforms=("instagram",))
        hashtags_post.hashtags = [f"#tag{i}" for i in range(32)]
        _, tag_warnings = format_instagram_caption(hashtags_post, hashtags_post.variants["instagram"])
        self.assertTrue(any("30 hashtags" in w for w in tag_warnings))

    def test_media_public_url_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp)
            media = project.root / "media" / "generated" / "card.png"
            media.parent.mkdir(parents=True, exist_ok=True)
            media.write_bytes(b"png")
            self.assertEqual(
                media_public_url(project.cfg, "https://cdn.example.test/", "media/generated/card.png"),
                "https://cdn.example.test/media/generated/card.png",
            )
            self.assertEqual(
                media_public_url(project.cfg, "https://cdn.example.test/root", "media/generated/card.png"),
                "https://cdn.example.test/root/media/generated/card.png",
            )
            self.assertEqual(media_public_url(project.cfg, "https://cdn.example.test/", "/etc/passwd"), "")
            self.assertEqual(media_public_url(project.cfg, "", "media/generated/card.png"), "")
            self.assertEqual(media_public_url(project.cfg, "not-a-url", "media/generated/card.png"), "")


# ---------------------------------------------------------------------------
# JSON HTTP helper
# ---------------------------------------------------------------------------
class JsonHttpTests(unittest.TestCase):
    def _client(self, session, *, geo=None, dry_run=False, attempts=1):
        return JsonHttpClient(
            "apitest", dry_run=dry_run, geo_block=geo or GEO_ON, timeout=1,
            max_attempts=attempts, base_delay=0.0, max_delay=0.0, session=session,
            default_headers={"X-Custom": "1"},
        )

    def test_success_and_dry_run(self) -> None:
        session = JSession([JResp(200, {"ok": True, "value": 3})])
        result = self._client(session).request("POST", "https://api.example.test/v1", json_body={"a": 1}, headers={"X-Extra": "2"})
        self.assertEqual(result, {"ok": True, "value": 3})
        call = session.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["headers"]["X-Custom"], "1")
        self.assertEqual(call["headers"]["X-Extra"], "2")
        self.assertEqual(call["headers"]["Accept"], "application/json")
        self.assertEqual(call["json"], {"a": 1})

        dry_session = JSession([])
        self.assertEqual(self._client(dry_session, dry_run=True).request("GET", "https://x.test"), {"dry_run": True})
        self.assertEqual(dry_session.calls, [])

    def test_error_classification(self) -> None:
        cases = [
            (401, {"error": {"message": "Invalid token", "type": "auth"}}, AuthError),
            (403, {"error": {"message": "Blocked in your country", "type": "geo"}}, GeoBlockedError),
            (404, {"message": "Unknown user id"}, PlatformConfigError),
            (422, {"error": {"message": "Invalid caption"}}, FormatError),
            (429, {"error": {"message": "Too many requests", "retry_after": 12}}, RateLimitedError),
            (503, {"error": {"message": "Service unavailable"}}, TransientError),
        ]
        for status, payload, expected in cases:
            session = JSession([JResp(status, payload)])
            with self.assertRaises(expected) as ctx:
                self._client(session).request("POST", "https://api.example.test/x", json_body={})
            if expected is RateLimitedError:
                self.assertEqual(ctx.exception.retry_after, 12.0)
            # error details should not include credentials (they were never passed)
            self.assertNotIn("Bearer", str(ctx.exception))

        # geo keywords only trigger when enabled
        err = classify_api_error(403, '{"error":{"message":"Blocked in your country"}}', {"enabled": False}, "x", "POST")
        self.assertIsInstance(err, AuthError)

    def test_network_error_retry_and_geo(self) -> None:
        with mock.patch("bot.utils.time.sleep"):
            session = JSession([JResp(500, {"error": {"message": "boom"}}), JResp(200, {"ok": True})])
            result = self._client(session, attempts=2).request("GET", "https://api.example.test/x")
            self.assertEqual(result, {"ok": True})
            self.assertEqual(len(session.calls), 2)

            session2 = JSession([requests.exceptions.ConnectionError("down"), JResp(200, {"ok": True})])
            geo_off = {**GEO_ON, "connection_errors_are_geo": False}
            result2 = self._client(session2, geo=geo_off, attempts=2).request("GET", "https://api.example.test/x")
            self.assertEqual(result2, {"ok": True})
            self.assertEqual(len(session2.calls), 2)

        session3 = JSession([requests.exceptions.ConnectionError("down")])
        with self.assertRaises(GeoBlockedError):
            self._client(session3).request("GET", "https://api.example.test/x")
        with self.assertRaises(GeoBlockedError):
            self._client(JSession([JResp(403, text="<html>Cloudflare blocked</html>")])).request("GET", "https://api.example.test/x")


# ---------------------------------------------------------------------------
# X
# ---------------------------------------------------------------------------
class XPublisherTests(unittest.TestCase):
    def _project(self, tmp: str, x_cfg: dict | None = None) -> TempProject:
        cfg = {"enabled": True, "focus_language": "en", "token_env": "X_API_TOKEN", **(x_cfg or {})}
        return TempProject(tmp, platforms={"x": cfg})

    def test_validate_and_language_focus(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(tmp)
            with env(X_API_TOKEN="xsecret"):
                pub = XPublisher(project.cfg)
            self.assertEqual(pub.validate(), [])
            self.assertEqual(pub.max_message_chars, 280)
            self.assertTrue(pub.accepts_language("en"))
            self.assertFalse(pub.accepts_language("fa"))

            with env():
                missing = XPublisher(project.cfg)
                self.assertTrue(any("X_API_TOKEN" in problem for problem in missing.validate()))

            with tempfile.TemporaryDirectory() as tmp2, env(X_API_TOKEN="xsecret"):
                bad = XPublisher(self._project(tmp2, {"max_message_chars": 500}).cfg)
                self.assertTrue(any("between 1 and 280" in problem for problem in bad.validate()))

    def test_format_short_long_and_media_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(X_API_TOKEN="xsecret"):
            project = self._project(tmp)
            pub = XPublisher(project.cfg)
            post = make_post("p_x_fmt", platforms=("x",), body="متن کوتاه")
            plan = pub.format(post, post.variants["x"])
            self.assertEqual([part["kind"] for part in plan.parts], ["text"])
            self.assertEqual(plan.warnings, [])
            self.assertIn("متن کوتاه", plan.parts[0]["text"])

            long_post = make_post("p_x_fmt_long", platforms=("x",), body=" ".join(["word"] * 150))
            long_plan = pub.format(long_post, long_post.variants["x"])
            self.assertGreater(len(long_plan.parts), 1)
            self.assertLessEqual(len(long_plan.parts), pub.max_thread_parts)
            for part in long_plan.parts:
                self.assertEqual(part["kind"], "text")
                self.assertLessEqual(x_weighted_len(part["text"]), 280)
            self.assertTrue(any("thread" in w for w in long_plan.warnings))

            # Threads disabled: one shortened tweet with the old warning.
            with tempfile.TemporaryDirectory() as tmp2, env(X_API_TOKEN="xsecret"):
                single_pub = XPublisher(self._project(tmp2, {"threads_enabled": False}).cfg)
                single_plan = single_pub.format(long_post, long_post.variants["x"])
                self.assertEqual(len(single_plan.parts), 1)
                self.assertLessEqual(x_weighted_len(single_plan.parts[0]["text"]), 280)
                self.assertTrue(any("shortened" in w for w in single_plan.warnings))

            # Tiny thread cap: tail is trimmed and a cap warning is added.
            parts, thread_warnings = format_x_thread(long_post, long_post.variants["x"], limit=80, max_parts=2)
            self.assertLessEqual(len(parts), 2)
            for part in parts:
                self.assertLessEqual(x_weighted_len(part), 80)
            self.assertTrue(any("thread cap" in w for w in thread_warnings))

            media_post = make_post(
                "p_x_media", platforms=("x",), media=[{"kind": "image", "url": "https://example.com/a.png"}],
            )
            media_plan = pub.format(media_post, media_post.variants["x"])
            self.assertTrue(any("media skipped" in w for w in media_plan.warnings))

    def test_send_and_healthcheck_recording(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(X_API_TOKEN="xsecret"):
            project = self._project(tmp)
            pub = XPublisher(project.cfg)
            client = RecordingClient([
                {"data": {"id": "42"}},
                {"data": {"id": "7", "username": "lumina_x", "name": "Lumina"}},
            ])
            pub.client = client
            post = make_post("p_x_send", platforms=("x",), body="متن کوتاه")
            result = pub.send(post, post.variants["x"])
            self.assertTrue(result.ok)
            self.assertEqual(result.external_id, "42")
            self.assertEqual(result.meta["url"], "https://x.com/i/web/status/42")
            self.assertEqual(client.calls[0]["method"], "POST")
            self.assertEqual(client.calls[0]["url"], "https://api.x.com/2/tweets")
            self.assertEqual(client.calls[0]["headers"]["Authorization"], "Bearer xsecret")
            self.assertIn("متن کوتاه", client.calls[0]["json"]["text"])

            health = pub.healthcheck()
            self.assertTrue(health["ok"])
            self.assertEqual(health["details"]["username"], "lumina_x")
            self.assertEqual(client.calls[1]["method"], "GET")
            self.assertEqual(client.calls[1]["url"], "https://api.x.com/2/users/me")

            failing = XPublisher(project.cfg)
            failing.client = RecordingClient([AuthError("bad token")])
            bad_health = failing.healthcheck()
            self.assertFalse(bad_health["ok"])
            self.assertEqual(bad_health["error_kind"], "auth")

    def test_thread_send_chain_and_partial_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(X_API_TOKEN="xsecret"):
            project = self._project(tmp)
            pub = XPublisher(project.cfg)
            post = make_post(
                "p_x_thread", platforms=("x",),
                body=" ".join(["threadword"] * 60),
            )
            post.language = "en"
            client = RecordingClient([
                {"data": {"id": "100"}},
                {"data": {"id": "101"}},
                {"data": {"id": "102"}},
                {"data": {"id": "103"}},
            ])
            pub.client = client
            result = pub.send(post, post.variants["x"])
            self.assertTrue(result.ok)
            self.assertEqual(result.external_id, "100")
            self.assertEqual(result.meta["url"], "https://x.com/i/web/status/100")
            self.assertEqual(result.meta["thread_length"], len(client.calls))
            self.assertGreaterEqual(len(client.calls), 2)
            self.assertNotIn("reply", client.calls[0]["json"])
            for index, call in enumerate(client.calls[1:], start=1):
                self.assertEqual(call["json"]["reply"]["in_reply_to_tweet_id"], str(100 + index - 1))
            self.assertEqual(result.meta["parts"], ["text"] * len(client.calls))

            partial_client = RecordingClient([{"data": {"id": "200"}}, TransientError("network down")])
            pub.client = partial_client
            post2 = make_post("p_x_partial", platforms=("x",), body=" ".join(["moreword"] * 60))
            post2.language = "en"
            with self.assertRaises(PartialSendError) as ctx:
                pub.send(post2, post2.variants["x"])
            self.assertFalse(ctx.exception.retryable)
            self.assertEqual(ctx.exception.kind, "partial")
            self.assertIn("partial_ids=200", ctx.exception.detail)
            self.assertEqual(len(partial_client.calls), 2)

    def test_dry_run_and_assisted_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(tmp, {"mode": "assisted"})
            with env():
                pub = XPublisher(project.cfg)
            self.assertTrue(pub.assisted_mode())
            self.assertEqual(pub.validate(), [])
            client = RecordingClient([RuntimeError("network must not be called")])
            pub.client = client
            health = pub.healthcheck()
            self.assertTrue(health["ok"])
            self.assertIn("assisted", health["message"])
            self.assertEqual(client.calls, [])

            dry = XPublisher(self._project(tmp).cfg, dry_run=True)
            dry.client = RecordingClient([RuntimeError("network must not be called")])
            post = make_post("p_x_dry", platforms=("x",), body="متن")
            result = dry.send(post, post.variants["x"])
            self.assertEqual(result.external_id, "dry-run")
            self.assertEqual(result.meta["parts"], ["text"])
            self.assertEqual(dry.client.calls, [])


# ---------------------------------------------------------------------------
# Instagram
# ---------------------------------------------------------------------------
class InstagramPublisherTests(unittest.TestCase):
    def _project(self, tmp: str, ig_cfg: dict) -> TempProject:
        return TempProject(tmp, platforms={"instagram": {"enabled": True, "token_env": "INSTAGRAM_ACCESS_TOKEN", **ig_cfg}})

    def _image(self, project: TempProject, name: str = "card.png") -> str:
        path = project.root / "media" / "generated" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\x89PNG\r\n\x1a\n")
        return f"media/generated/{name}"

    def test_assisted_is_default_and_needs_no_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(tmp, {})
            with env():
                pub = InstagramPublisher(project.cfg)
            self.assertEqual(pub.mode, "assisted")
            self.assertTrue(pub.assisted_mode())
            self.assertEqual(pub.validate(), [])
            pub.client = RecordingClient([RuntimeError("no network in assisted mode")])
            health = pub.healthcheck()
            self.assertTrue(health["ok"])
            self.assertEqual(health["details"]["mode"], "assisted")
            self.assertEqual(pub.client.calls, [])

            post = make_post("p_ig_asst", platforms=("instagram",), body="کپشن تست")
            plan = pub.format(post, post.variants["instagram"])
            self.assertEqual([part["kind"] for part in plan.parts], ["caption"])
            self.assertTrue(any("requires at least one image" in w for w in plan.warnings))
            with self.assertRaises(PlatformConfigError):
                pub.send(post, post.variants["instagram"])

            dry = InstagramPublisher(project.cfg, dry_run=True)
            dry.client = RecordingClient([RuntimeError("no network in dry-run")])
            result = dry.send(post, post.variants["instagram"])
            self.assertEqual(result.external_id, "dry-run")
            self.assertEqual(dry.client.calls, [])

    def test_api_validation_media_mapping_and_send(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(tmp, {
                "mode": "api",
                "ig_user_id": "1789",
                "image_base_url": "https://cdn.example.test/",
            })
            first = self._image(project, "a.png")
            second = self._image(project, "b.png")
            with env(INSTAGRAM_ACCESS_TOKEN="igsecret"):
                pub = InstagramPublisher(project.cfg)
            self.assertFalse(pub.assisted_mode())
            self.assertEqual(pub.validate(), [])

            post = make_post(
                "p_ig_one", platforms=("instagram",), body="کپشن کوتاه",
                media=[{"kind": "image", "path": first}],
            )
            plan = pub.format(post, post.variants["instagram"])
            self.assertEqual([part["kind"] for part in plan.parts], ["image", "caption"])
            self.assertEqual(plan.parts[0]["urls"], ["https://cdn.example.test/media/generated/a.png"])

            client = RecordingClient([{"id": "container_1"}, {"id": "media_1"}])
            pub.client = client
            result = pub.send(post, post.variants["instagram"])
            self.assertEqual(result.external_id, "media_1")
            self.assertEqual(result.meta["parts"], ["image", "caption"])
            self.assertEqual(len(client.calls), 2)
            create = client.calls[0]
            self.assertEqual(create["method"], "POST")
            self.assertEqual(create["url"], "https://graph.facebook.com/v21.0/1789/media")
            self.assertEqual(create["data"]["access_token"], "igsecret")
            self.assertEqual(create["data"]["image_url"], "https://cdn.example.test/media/generated/a.png")
            self.assertIn("کپشن کوتاه", create["data"]["caption"])
            publish_call = client.calls[1]
            self.assertEqual(publish_call["url"], "https://graph.facebook.com/v21.0/1789/media_publish")
            self.assertEqual(publish_call["data"]["creation_id"], "container_1")

            # Carousel: two children + parent container + publish
            carousel_post = make_post(
                "p_ig_two", platforms=("instagram",), body="کاروسل",
                media=[{"kind": "image", "path": first}, {"kind": "image", "path": second}],
            )
            pub.client = RecordingClient([{"id": "c1"}, {"id": "c2"}, {"id": "parent"}, {"id": "media_2"}])
            result2 = pub.send(carousel_post, carousel_post.variants["instagram"])
            self.assertEqual(result2.external_id, "media_2")
            self.assertEqual(result2.meta["parts"], ["carousel", "caption"])
            calls = pub.client.calls
            self.assertEqual(len(calls), 4)
            self.assertEqual(calls[0]["data"]["is_carousel_item"], "true")
            self.assertEqual(calls[1]["data"]["is_carousel_item"], "true")
            self.assertEqual(calls[2]["data"]["media_type"], "CAROUSEL")
            self.assertEqual(calls[2]["data"]["children"], "c1,c2")
            self.assertIn("کاروسل", calls[2]["data"]["caption"])
            self.assertEqual(calls[3]["data"]["creation_id"], "parent")

            health_client = RecordingClient([{"id": "1789", "username": "lumina_ig"}])
            pub.client = health_client
            health = pub.healthcheck()
            self.assertTrue(health["ok"])
            self.assertEqual(health["details"]["username"], "lumina_ig")
            self.assertEqual(health_client.calls[0]["method"], "GET")
            self.assertEqual(health_client.calls[0]["url"], "https://graph.facebook.com/v21.0/1789")
            self.assertEqual(health_client.calls[0]["params"]["fields"], "id,username")
            self.assertEqual(health_client.calls[0]["params"]["access_token"], "igsecret")

            # Missing media is a FormatError in API mode and makes no network call
            empty_post = make_post("p_ig_none", platforms=("instagram",), body="بدون تصویر")
            pub.client = RecordingClient([RuntimeError("no network for missing media")])
            with self.assertRaises(FormatError):
                pub.send(empty_post, empty_post.variants["instagram"])
            self.assertEqual(pub.client.calls, [])

            # Missing local file / outside root are skipped with warnings
            missing_post = make_post(
                "p_ig_missing", platforms=("instagram",),
                media=[{"kind": "image", "path": "media/generated/nope.png"}],
            )
            missing_plan = pub.format(missing_post, missing_post.variants["instagram"])
            self.assertTrue(any("missing" in w for w in missing_plan.warnings))

    def test_api_validation_reports_missing_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(tmp, {"mode": "api", "ig_user_id": "", "image_base_url": ""})
            with env():
                pub = InstagramPublisher(project.cfg)
            problems = pub.validate()
            self.assertTrue(any("INSTAGRAM_ACCESS_TOKEN" in p for p in problems))
            self.assertTrue(any("ig_user_id" in p for p in problems))
            self.assertTrue(any("image_base_url" in p for p in problems))
            health = pub.healthcheck()
            self.assertFalse(health["ok"])
            self.assertEqual(health["error_kind"], "config")

    def test_env_user_id_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(tmp, {"mode": "api", "image_base_url": "https://cdn.example.test/"})
            with env(INSTAGRAM_ACCESS_TOKEN="tok", INSTAGRAM_USER_ID="999"):
                pub = InstagramPublisher(project.cfg)
            self.assertEqual(pub.ig_user_id, "999")
            self.assertEqual(pub.validate(), [])


# ---------------------------------------------------------------------------
# Eitaa / Rubika
# ---------------------------------------------------------------------------
class EitaaPublisherTests(unittest.TestCase):
    def _project(self, tmp: str, eitaa_cfg: dict | None = None) -> TempProject:
        return TempProject(tmp, platforms={
            "eitaa": {"enabled": True, "channel_id": "@eitaa_test", "token_env": "EITAA_BOT_TOKEN", **(eitaa_cfg or {})},
        })

    def test_defaults_validation_and_text_only_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(tmp)
            with env(EITAA_BOT_TOKEN="eitaa_tok"):
                pub = EitaaPublisher(project.cfg)
            self.assertEqual(pub.base_url, "https://eitaayar.ir/api/")
            self.assertEqual(pub.client.base_url, "https://eitaayar.ir/api/")
            self.assertEqual(pub.validate(), [])
            post = make_post(
                "p_eitaa_plan", platforms=("eitaa",), body="متن ایتا",
                media=[{"kind": "image", "url": "https://example.com/a.png"}],
            )
            plan = pub.format(post, post.variants["eitaa"])
            self.assertEqual([part["kind"] for part in plan.parts], ["text"])
            self.assertTrue(any("photos are disabled" in w for w in plan.warnings))

            with env():
                missing = EitaaPublisher(project.cfg)
                problems = missing.validate()
                self.assertTrue(any("EITAA_BOT_TOKEN" in p for p in problems))

            with tempfile.TemporaryDirectory() as tmp2, env():
                no_channel = EitaaPublisher(self._project(tmp2, {"channel_id": ""}).cfg)
                self.assertTrue(any("channel_id" in p for p in no_channel.validate()))

    def test_send_healthcheck_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(tmp)
            with env(EITAA_BOT_TOKEN="eitaa_tok"):
                pub = EitaaPublisher(project.cfg)
            fake = FakeClient(responses={"sendMessage": {"message_id": 77}})
            pub.client = fake
            post = make_post("p_eitaa_send", platforms=("eitaa",), body="سلام ایتا")
            result = pub.send(post, post.variants["eitaa"])
            self.assertTrue(result.ok)
            self.assertEqual(result.external_id, "77")
            self.assertEqual(fake.methods(), ["sendMessage"])
            payload = fake.payloads("sendMessage")[0]
            self.assertEqual(payload["chat_id"], "@eitaa_test")
            self.assertEqual(payload["parse_mode"], "HTML")

            health = pub.healthcheck()
            self.assertTrue(health["ok"])  # FakeClient default responses are generic dicts

            dry = EitaaPublisher(project.cfg, dry_run=True)
            dry.client = FakeClient()
            dry_result = dry.send(post, post.variants["eitaa"])
            self.assertEqual(dry_result.external_id, "dry-run")
            self.assertEqual(dry.client.calls, [])


class RubikaPublisherTests(unittest.TestCase):
    def _project(self, tmp: str) -> TempProject:
        return TempProject(tmp, platforms={
            "rubika": {"enabled": True, "channel_id": "@rubika_test", "token_env": "RUBIKA_BOT_TOKEN"},
        })

    def test_client_status_envelope_and_error_fallback(self) -> None:
        session = JSession([
            JResp(200, {"status": "OK", "data": {"message_id": 88}}),
            JResp(401, {"ok": False, "error_code": 401, "description": "Unauthorized"}),
        ])
        client = RubikaClient("https://botapi.rubika.ir/v3/", "TOK", label="rubika", geo_block=GEO_ON, max_attempts=1, base_delay=0, max_delay=0, session=session)
        result = client.call("sendMessage", {"chat_id": "@c", "text": "hi"})
        self.assertEqual(result, {"message_id": 88})
        self.assertTrue(session.calls[0]["url"].endswith("/v3/TOK/sendMessage"))

        with self.assertRaises(AuthError):
            client.call("sendMessage", {"chat_id": "@c", "text": "hi"})

        error_session = JSession([JResp(200, {"status": "ERROR", "status_det": "Invalid input"})])
        error_client = RubikaClient("https://botapi.rubika.ir/v3/", "TOK", label="rubika", geo_block=GEO_ON, max_attempts=1, base_delay=0, max_delay=0, session=error_session)
        with self.assertRaises(FormatError):
            error_client.call("sendMessage", {"chat_id": "@c", "text": "hi"})

        geo_session = JSession([JResp(403, text="<html>Cloudflare blocked</html>")])
        geo_client = RubikaClient("https://botapi.rubika.ir/v3/", "TOK", label="rubika", geo_block=GEO_ON, max_attempts=1, base_delay=0, max_delay=0, session=geo_session)
        with self.assertRaises(GeoBlockedError):
            geo_client.call("sendMessage", {"chat_id": "@c", "text": "hi"})

    def test_publisher_defaults_send_and_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(tmp)
            with env(RUBIKA_BOT_TOKEN="rubika_tok"):
                pub = RubikaPublisher(project.cfg)
            self.assertEqual(pub.base_url, "https://botapi.rubika.ir/v3/")
            self.assertIsInstance(pub.client, RubikaClient)
            self.assertEqual(pub.client.base_url, "https://botapi.rubika.ir/v3/")
            self.assertEqual(pub.validate(), [])

            post = make_post(
                "p_rubika", platforms=("rubika",), body="متن روبیکا",
                media=[{"kind": "image", "url": "https://example.com/a.png"}],
            )
            plan = pub.format(post, post.variants["rubika"])
            self.assertEqual([part["kind"] for part in plan.parts], ["text"])
            self.assertTrue(any("photos are disabled" in w for w in plan.warnings))

            fake = FakeClient(responses={"sendMessage": {"message_id": 55}})
            pub.client = fake
            result = pub.send(post, post.variants["rubika"])
            self.assertEqual(result.external_id, "55")
            self.assertEqual(fake.payloads("sendMessage")[0]["chat_id"], "@rubika_test")

            with env():
                missing = RubikaPublisher(project.cfg)
                self.assertTrue(any("RUBIKA_BOT_TOKEN" in p for p in missing.validate()))


# ---------------------------------------------------------------------------
# Assisted packs
# ---------------------------------------------------------------------------
class AssistedPackPart3Tests(unittest.TestCase):
    def test_platform_specific_packs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp)
            x_post = make_post(
                "p_pack_x", platforms=("x",), body=" ".join(["word"] * 120),
                media=[{"kind": "image", "path": "media/generated/a.png"}],
            )
            x_pack = build_pack(project.cfg, x_post, x_post.variants["x"], "x", now=NOW, reason="test")
            self.assertEqual(x_pack["id"], "asst_x_p_pack_x")
            self.assertFalse(x_pack["media_required"])
            self.assertGreater(len(x_pack["thread_parts"]), 1)
            for part in x_pack["thread_parts"]:
                self.assertLessEqual(x_weighted_len(part), 280)
            self.assertIn(x_pack["thread_parts"][0], x_pack["text"])
            self.assertEqual(len(x_pack["media"]), 1)
            self.assertIn("۲۸۰", x_pack["instructions_fa"])
            self.assertIn("زنجیره", x_pack["instructions_fa"])
            self.assertEqual(x_pack["platform"], "x")

            ig_post = make_post(
                "p_pack_ig", platforms=("instagram",), body="کپشن اینستاگرام",
                media=[{"kind": "image", "path": "media/generated/a.png"}],
            )
            ig_pack = build_pack(project.cfg, ig_post, ig_post.variants["instagram"], "instagram", now=NOW, reason="assisted mode")
            self.assertEqual(ig_pack["id"], "asst_instagram_p_pack_ig")
            self.assertTrue(ig_pack["media_required"])
            self.assertIn("اینستاگرام", ig_pack["instructions_fa"])
            self.assertIn("کپشن اینستاگرام", ig_pack["text"])

            eitaa_post = make_post("p_pack_eitaa", platforms=("eitaa",))
            eitaa_pack = build_pack(project.cfg, eitaa_post, eitaa_post.variants["eitaa"], "eitaa", now=NOW)
            self.assertIn("ایتا", eitaa_pack["instructions_fa"])
            self.assertFalse(eitaa_pack["media_required"])


# ---------------------------------------------------------------------------
# Pipeline integration
# ---------------------------------------------------------------------------
def _pipeline_setup(tmp: str, platforms: dict, posts: list[Post], extra: dict | None = None):
    project = TempProject(
        tmp, platforms=platforms,
        extra={"content": {"approval": {"mode": "off"}}, **(extra or {})},
    )
    state = StateStore.load(project.cfg.path("state"))
    queue = QueueStore.load(project.cfg.path("queue"))
    for post in posts:
        queue.add(post)
    state.save()
    queue.save()
    return project, project.cfg, state, queue


class Part3PipelineTests(unittest.TestCase):
    def test_x_language_focus_skips_other_language_in_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_x_fa", platforms=("x",), scheduled_at=to_iso(NOW))
            project, cfg, _, _ = _pipeline_setup(tmp, {"x": {"enabled": True, "focus_language": "en"}}, [post])
            admin = FakeClient()
            summary = run_publish(
                cfg, admin_client=admin, poll_admin=False, healthcheck=False, now=NOW,
            )
            self.assertEqual(len(summary.skipped), 1)
            self.assertIn("focus_language", summary.skipped[0]["reason"])
            self.assertEqual(summary.errors, [])
            saved = QueueStore.load(cfg.path("queue")).find("p_x_fa").variants["x"]
            self.assertEqual(saved.status, "skipped")
            self.assertIn("focus_language", saved.last_error)
            state = StateStore.load(cfg.path("state"))
            self.assertEqual(state.daily_counts(cfg.local_day(NOW))["skipped"], {"x": 1})
            self.assertEqual(admin.payloads("sendMessage"), [])

        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_x_en", platforms=("x",), scheduled_at=to_iso(NOW))
            post.language = "en"
            project, cfg, _, _ = _pipeline_setup(tmp, {"x": {"enabled": True, "focus_language": "en"}}, [post])
            state_before = cfg.path("state").read_text(encoding="utf-8")
            queue_before = cfg.path("queue").read_text(encoding="utf-8")
            admin = FakeClient()
            summary = run_publish(
                cfg, admin_client=admin, poll_admin=False, healthcheck=False, now=NOW, dry_run=True,
            )
            self.assertEqual(summary.skipped, [])
            self.assertEqual(len(summary.planned), 1)
            self.assertEqual(summary.planned[0]["platform"], "x")
            self.assertEqual(summary.planned[0]["parts"], ["text"])
            self.assertEqual(cfg.path("state").read_text(encoding="utf-8"), state_before)
            self.assertEqual(cfg.path("queue").read_text(encoding="utf-8"), queue_before)
            self.assertEqual(admin.payloads("sendMessage"), [])

    def test_instagram_assisted_mode_pipeline_creates_pack_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post(
                "p_ig_pipe", platforms=("instagram",), scheduled_at=to_iso(NOW),
                media=[{"kind": "image", "path": "media/generated/card.png"}],
            )
            _, cfg, _, _ = _pipeline_setup(tmp, {"instagram": {"enabled": True, "mode": "assisted"}}, [post])
            admin = FakeClient()
            summary = run_publish(
                cfg, admin_client=admin, poll_admin=False, healthcheck=False, now=NOW,
            )
            self.assertEqual(len(summary.assisted), 1)
            self.assertEqual(summary.assisted[0]["platform"], "instagram")
            self.assertEqual(summary.assisted[0]["pack_id"], "asst_instagram_p_ig_pipe")
            self.assertTrue(summary.assisted[0]["notified"])
            self.assertEqual(summary.counts()["planned"], 0)

            variant = QueueStore.load(cfg.path("queue")).find("p_ig_pipe").variants["instagram"]
            self.assertEqual(variant.status, "assisted")
            self.assertEqual(variant.error_kind, "assisted_mode")
            self.assertEqual(variant.assisted_pack_id, "asst_instagram_p_ig_pipe")

            packs = load_packs(cfg)
            self.assertEqual(len(packs), 1)
            self.assertTrue(packs[0]["media_required"])
            self.assertIn("اینستاگرام", packs[0]["instructions_fa"])
            self.assertEqual(len(packs[0]["media"]), 1)

            sent = admin.payloads("sendMessage")
            self.assertEqual(len(sent), 1)
            self.assertIn("رسانه الزامی", sent[0]["text"])
            state = StateStore.load(cfg.path("state"))
            self.assertEqual(state.daily_counts(cfg.local_day(NOW))["assisted"], {"instagram": 1})

        # Dry-run: plans the assisted item, writes nothing at all.
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_ig_dry", platforms=("instagram",), scheduled_at=to_iso(NOW))
            _, cfg, _, _ = _pipeline_setup(tmp, {"instagram": {"enabled": True, "mode": "assisted"}}, [post])
            state_before = cfg.path("state").read_text(encoding="utf-8")
            queue_before = cfg.path("queue").read_text(encoding="utf-8")
            admin = FakeClient()
            summary = run_publish(
                cfg, admin_client=admin, poll_admin=False, healthcheck=False, now=NOW, dry_run=True,
            )
            self.assertEqual(len(summary.planned), 1)
            self.assertTrue(summary.planned[0]["assisted"])
            self.assertTrue(any("assisted mode" in w for w in summary.planned[0]["warnings"]))
            self.assertEqual(cfg.path("state").read_text(encoding="utf-8"), state_before)
            self.assertEqual(cfg.path("queue").read_text(encoding="utf-8"), queue_before)
            self.assertEqual(list(cfg.path("assisted_dir").glob("*.json")), [])
            self.assertEqual(admin.payloads("sendMessage"), [])

    def test_eitaa_geo_block_falls_back_to_assisted_pack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_eitaa_geo", platforms=("eitaa",), scheduled_at=to_iso(NOW))
            project, cfg, state, _ = _pipeline_setup(tmp, {
                "eitaa": {"enabled": True, "channel_id": "@eitaa_test", "token_env": "EITAA_BOT_TOKEN"},
            }, [post])
            with env(EITAA_BOT_TOKEN="eitaa_tok"):
                pub = EitaaPublisher(cfg)
            pub.client = FakeClient(responses={"sendMessage": GeoBlockedError("connection refused")})
            admin = FakeClient()
            summary = run_publish(
                cfg, publishers={"eitaa": pub}, admin_client=admin,
                poll_admin=False, healthcheck=False, now=NOW,
            )
            self.assertEqual(len(summary.assisted), 1)
            self.assertEqual(summary.assisted[0]["platform"], "eitaa")
            saved_state = StateStore.load(cfg.path("state"))
            self.assertEqual(saved_state.platform_health("eitaa")["status"], "geo_blocked")
            packs = load_packs(cfg)
            self.assertEqual(packs[0]["id"], "asst_eitaa_p_eitaa_geo")
            self.assertIn("ایتا", packs[0]["instructions_fa"])
            self.assertEqual(len(admin.payloads("sendMessage")), 1)

    def test_x_success_records_monthly_usage_and_cap_falls_back_to_assisted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_x_usage", platforms=("x",), scheduled_at=to_iso(NOW))
            post.language = "en"
            project, cfg, state, _ = _pipeline_setup(
                tmp,
                {"x": {"enabled": True, "focus_language": "en", "monthly_post_limit": 5}},
                [post],
            )
            with env(X_API_TOKEN="xsecret"):
                pub = XPublisher(cfg)
            pub.client = RecordingClient([{"data": {"id": "900"}}])
            admin = FakeClient()
            summary = run_publish(
                cfg, publishers={"x": pub}, admin_client=admin,
                poll_admin=False, healthcheck=False, now=NOW,
            )
            self.assertEqual(len(summary.published), 1)
            self.assertEqual(summary.published[0]["external_id"], "900")
            saved = StateStore.load(cfg.path("state"))
            month = NOW.strftime("%Y-%m")
            usage = saved.platform_usage("x", month)
            self.assertEqual(usage["posts"], 1)
            self.assertEqual(usage["requests"], 1)

        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_x_cap", platforms=("x",), scheduled_at=to_iso(NOW))
            post.language = "en"
            project, cfg, state, _ = _pipeline_setup(
                tmp,
                {"x": {"enabled": True, "focus_language": "en", "monthly_post_limit": 2}},
                [post],
            )
            month = NOW.strftime("%Y-%m")
            state.record_platform_usage("x", month, posts=2, requests=2, now=NOW)
            state.save()
            with env(X_API_TOKEN="xsecret"):
                pub = XPublisher(cfg)
            pub.client = RecordingClient([RuntimeError("network must not be called at cap")])
            admin = FakeClient()
            summary = run_publish(
                cfg, publishers={"x": pub}, admin_client=admin,
                poll_admin=False, healthcheck=False, now=NOW,
            )
            self.assertEqual(summary.published, [])
            self.assertEqual(len(summary.assisted), 1)
            self.assertIn("monthly post cap", summary.assisted[0]["reason"])
            self.assertEqual(pub.client.calls, [])
            saved = StateStore.load(cfg.path("state"))
            variant = QueueStore.load(cfg.path("queue")).find("p_x_cap").variants["x"]
            self.assertEqual(variant.status, "assisted")
            self.assertEqual(variant.error_kind, "monthly_cap")
            self.assertEqual(saved.platform_usage("x", month)["requests"], 2)
            packs = load_packs(cfg)
            self.assertEqual(len(packs), 1)
            self.assertIn("monthly post cap", packs[0]["reason"])

        # Dry-run at cap reports a planned assisted item and writes nothing.
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post("p_x_cap_dry", platforms=("x",), scheduled_at=to_iso(NOW))
            post.language = "en"
            project, cfg, state, _ = _pipeline_setup(
                tmp,
                {"x": {"enabled": True, "focus_language": "en", "monthly_post_limit": 1}},
                [post],
            )
            state.record_platform_usage("x", NOW.strftime("%Y-%m"), posts=1, requests=1, now=NOW)
            state.save()
            state_before = cfg.path("state").read_text(encoding="utf-8")
            queue_before = cfg.path("queue").read_text(encoding="utf-8")
            with env(X_API_TOKEN="xsecret"):
                pub = XPublisher(cfg)
            pub.client = RecordingClient([RuntimeError("no network at cap")])
            admin = FakeClient()
            summary = run_publish(
                cfg, publishers={"x": pub}, admin_client=admin,
                poll_admin=False, healthcheck=False, now=NOW, dry_run=True,
            )
            self.assertEqual(len(summary.planned), 1)
            self.assertTrue(summary.planned[0]["assisted"])
            self.assertTrue(any("monthly post cap" in w for w in summary.planned[0]["warnings"]))
            self.assertEqual(pub.client.calls, [])
            self.assertEqual(cfg.path("state").read_text(encoding="utf-8"), state_before)
            self.assertEqual(cfg.path("queue").read_text(encoding="utf-8"), queue_before)
            self.assertEqual(list(cfg.path("assisted_dir").glob("*.json")), [])

    def test_x_monthly_cap_projects_thread_parts_and_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            post = make_post(
                "p_x_proj", platforms=("x",), scheduled_at=to_iso(NOW),
                body=" ".join(["projectionword"] * 90),
            )
            post.language = "en"
            project, cfg, state, _ = _pipeline_setup(
                tmp,
                {
                    "x": {
                        "enabled": True, "focus_language": "en", "monthly_post_limit": 2,
                        "threads_enabled": True, "max_thread_parts": 4,
                    },
                },
                [post],
            )
            month = NOW.strftime("%Y-%m")
            # Used is below the cap (1 < 2), but the projected thread parts push it over.
            state.record_platform_usage("x", month, posts=1, requests=1, now=NOW)
            state.save()
            with env(X_API_TOKEN="xsecret"):
                pub = XPublisher(cfg)
            pub.client = RecordingClient([RuntimeError("network must not be called when thread exceeds cap")])
            admin = FakeClient()
            summary = run_publish(
                cfg, publishers={"x": pub}, admin_client=admin,
                poll_admin=False, healthcheck=False, now=NOW,
            )
            self.assertEqual(summary.published, [])
            self.assertEqual(len(summary.assisted), 1)
            self.assertEqual(pub.client.calls, [])
            self.assertIn("monthly post cap", summary.assisted[0]["reason"])
            self.assertIn("1+", summary.assisted[0]["reason"])
            self.assertIn("/2", summary.assisted[0]["reason"])
            saved = StateStore.load(cfg.path("state"))
            self.assertEqual(saved.platform_usage("x", month)["posts"], 1)
            self.assertEqual(saved.platform_usage("x", month)["requests"], 1)

    def test_dashboard_summary_reports_mode_and_adapters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = TempProject(tmp, platforms={
                "instagram": {"enabled": True, "mode": "assisted"},
                "x": {"enabled": True, "focus_language": "en"},
            })
            summary = config_summary(project.cfg)
            by_name = {row["name"]: row for row in summary["platforms"]}
            self.assertTrue({"telegram", "bale", "eitaa", "rubika", "x", "instagram"} <= set(by_name))
            self.assertEqual(by_name["instagram"]["mode"], "assisted")
            self.assertEqual(by_name["x"]["mode"], "")
            self.assertTrue(all(row["adapter_available"] for row in by_name.values()))
            self.assertEqual(PLANNED_PLATFORMS, {})
            self.assertEqual(set(PUBLISHERS), {"telegram", "bale", "eitaa", "rubika", "x", "instagram"})


if __name__ == "__main__":
    unittest.main()
