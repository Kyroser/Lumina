"""Part 2 LLM service tests: JSON repair, provider adapters, quota, cache, dry-run."""

from __future__ import annotations

import json
import tempfile
import unittest
from unittest.mock import patch

import requests

from bot.config import Config
from bot.errors import LLMError
from bot.llm import LLMResult, LLMService, extract_json_object, _gemini_payload, _openai_payload, _retry_after_seconds
from bot.state import StateStore

from tests.helpers import NOW, TempProject, env


class FakeJSONResponse:
    def __init__(self, status_code: int = 200, json_data=None, text: str | None = None) -> None:
        self.status_code = status_code
        self.json_data = json_data
        self.text = text if text is not None else (json.dumps(json_data, ensure_ascii=False) if json_data is not None else "")

    def json(self):
        if self.json_data is None:
            return json.loads(self.text)
        return self.json_data


class FakePostSession:
    def __init__(self, routes):
        self.routes = routes
        self.calls: list[dict] = []

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        value = self.routes.get(url)
        if callable(value):
            value = value(url, kwargs)
        if isinstance(value, list):
            value = value.pop(0) if value else FakeJSONResponse(500, {"error": {"message": "no more"}})
        if isinstance(value, Exception):
            raise value
        if value is None:
            return FakeJSONResponse(404, {"error": {"message": "not found"}})
        return value

    def get(self, url, **kwargs):  # pragma: no cover
        raise AssertionError("LLM service must not GET")


def gemini_reply(payload_obj) -> FakeJSONResponse:
    text = payload_obj if isinstance(payload_obj, str) else json.dumps(payload_obj, ensure_ascii=False)
    return FakeJSONResponse(200, {"candidates": [{"content": {"parts": [{"text": text}]}}]})


def groq_reply(payload_obj) -> FakeJSONResponse:
    text = payload_obj if isinstance(payload_obj, str) else json.dumps(payload_obj, ensure_ascii=False)
    return FakeJSONResponse(200, {"choices": [{"message": {"role": "assistant", "content": text}}]})


def llm_project(tmp: str, *, extra: dict | None = None) -> TempProject:
    base = {
        "llm": {
            "providers": [
                {"name": "gemini", "enabled": True, "token_env": "GEMINI_API_KEY", "model": "gemini-test", "daily_limit": 2},
                {"name": "groq", "enabled": True, "token_env": "GROQ_API_KEY", "model": "groq-test", "daily_limit": 3},
            ],
            "temperature": 0.4,
            "max_output_tokens": 900,
            "max_requests_per_run": 5,
            "cache_enabled": True,
        }
    }
    if extra:
        for key, value in extra.items():
            if isinstance(value, dict) and isinstance(base.get(key), dict):
                base[key] = {**base[key], **value}
            else:
                base[key] = value
    return TempProject(tmp, extra=base)


class ExtractJsonTests(unittest.TestCase):
    def test_extract_json_handles_fences_noise_and_trailing_commas(self) -> None:
        self.assertEqual(extract_json_object("```json\n{\"a\": 1}\n```"), {"a": 1})
        self.assertEqual(extract_json_object("Here is the post:\n{\"a\": [1, 2,],}\nThanks"), {"a": [1, 2]})
        self.assertEqual(extract_json_object('{"title": "سلام"}'), {"title": "سلام"})
        for bad in ("", "no json here", "[1, 2, 3]", "{broken", None):
            with self.assertRaises(LLMError):
                extract_json_object(bad)  # type: ignore[arg-type]

    def test_payload_builders(self) -> None:
        g = _gemini_payload("sys", "user", 0.2, 500)
        self.assertEqual(g["generationConfig"]["maxOutputTokens"], 500)
        self.assertEqual(g["generationConfig"]["temperature"], 0.2)
        self.assertEqual(g["generationConfig"]["responseMimeType"], "application/json")
        self.assertEqual(g["system_instruction"]["parts"][0]["text"], "sys")
        self.assertEqual(g["contents"][0]["parts"][0]["text"], "user")
        o = _openai_payload("m1", "sys", "user", 0.2, 500)
        self.assertEqual(o["model"], "m1")
        self.assertEqual(o["messages"][0]["role"], "system")
        self.assertEqual(o["messages"][1]["content"], "user")
        self.assertEqual(o["response_format"], {"type": "json_object"})

    def test_retry_after_seconds_parsing(self) -> None:
        self.assertEqual(_retry_after_seconds("Please try again in 630ms."), 0.63)
        self.assertAlmostEqual(_retry_after_seconds("Please try again in 28.0724s."), 28.0724)
        self.assertAlmostEqual(_retry_after_seconds("Please try again in 20.8s"), 20.8)
        self.assertEqual(_retry_after_seconds("Please try again in 2m30s"), 150.0)
        self.assertEqual(_retry_after_seconds("Retry-After: 12s"), 12.0)
        self.assertIsNone(_retry_after_seconds("no delay here"))


class LLMServiceTests(unittest.TestCase):
    def test_gemini_request_shape_cache_and_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(GEMINI_API_KEY="gem-secret-123"):
            project = llm_project(tmp)
            state = StateStore.load(project.cfg.path("state"))
            session = FakePostSession({"https://generativelanguage.googleapis.com/v1beta/models/gemini-test:generateContent": gemini_reply({"title": "سلام"})})
            service = LLMService(project.cfg, state, now=NOW, session=session)
            result = service.generate_json("system prompt", "user prompt", cache_salt="salt-1")
            self.assertIsInstance(result, LLMResult)
            self.assertEqual(result.provider, "gemini")
            self.assertEqual(result.model, "gemini-test")
            self.assertFalse(result.cached)
            self.assertEqual(result.data, {"title": "سلام"})
            self.assertEqual(state.quota_used("gemini", service.day), 1)
            self.assertEqual(len(session.calls), 1)
            call = session.calls[0]
            self.assertEqual(call["params"], {"key": "gem-secret-123"})
            self.assertEqual(call["json"]["contents"][0]["parts"][0]["text"], "user prompt")
            self.assertEqual(call["json"]["system_instruction"]["parts"][0]["text"], "system prompt")
            self.assertEqual(call["timeout"], 60)
            self.assertEqual(state.data["llm_events"][-1]["kind"], "ok")
            self.assertNotIn("gem-secret-123", json.dumps(state.data["llm_events"]))

            # Identical request is served from state cache (no quota, no new call).
            cached = service.generate_json("system prompt", "user prompt", cache_salt="salt-1")
            self.assertTrue(cached.cached)
            self.assertEqual(cached.provider, "gemini")
            self.assertEqual(cached.data, {"title": "سلام"})
            self.assertEqual(len(session.calls), 1)
            self.assertEqual(state.quota_used("gemini", service.day), 1)

            # Different prompt hits the provider again.
            session.routes["https://generativelanguage.googleapis.com/v1beta/models/gemini-test:generateContent"] = gemini_reply({"title": "دوم"})
            second = service.generate_json("system prompt", "another prompt", cache_salt="salt-2")
            self.assertEqual(second.data, {"title": "دوم"})
            self.assertEqual(len(session.calls), 2)
            self.assertEqual(state.quota_used("gemini", service.day), 2)

    def test_groq_json_mode_400_retries_without_response_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(GROQ_API_KEY="groq-secret"):
            project = llm_project(tmp, extra={"llm": {"providers": [
                {"name": "groq", "enabled": True, "token_env": "GROQ_API_KEY", "model": "openai/gpt-oss-120b", "daily_limit": 3},
            ]}})
            state = StateStore.load(project.cfg.path("state"))
            route = "https://api.groq.com/openai/v1/chat/completions"
            session = FakePostSession({route: [
                FakeJSONResponse(400, {"error": {"message": "Failed to generate JSON. Please adjust your prompt."}}),
                groq_reply({"title": "بازیابی شد"}),
            ]})
            service = LLMService(project.cfg, state, now=NOW, session=session)
            result = service.generate_json("system", "user")
            self.assertEqual(result.data, {"title": "بازیابی شد"})
            self.assertEqual(result.provider, "groq")
            self.assertEqual(len(session.calls), 2)
            self.assertEqual(session.calls[0]["json"]["reasoning_effort"], "low")
            self.assertEqual(session.calls[0]["json"]["response_format"], {"type": "json_object"})
            self.assertNotIn("response_format", session.calls[1]["json"])
            self.assertEqual(session.calls[1]["json"]["reasoning_effort"], "low")
            self.assertEqual(state.quota_used("groq", service.day), 1)

    def test_cache_can_be_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(GEMINI_API_KEY="k"):
            project = llm_project(tmp, extra={"llm": {"cache_enabled": False}})
            state = StateStore.load(project.cfg.path("state"))
            reply = {"title": "x"}
            route = "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:generateContent"
            session = FakePostSession({route: [gemini_reply(reply), gemini_reply(reply)]})
            service = LLMService(project.cfg, state, now=NOW, session=session)
            a = service.generate_json("s", "u")
            b = service.generate_json("s", "u")
            self.assertFalse(a.cached)
            self.assertFalse(b.cached)
            self.assertEqual(len(session.calls), 2)
            self.assertNotIn("llm_cache", {k: v for k, v in state.data.items() if v})

    def test_provider_fallback_on_http_error_and_missing_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(GEMINI_API_KEY="gem-secret-123", GROQ_API_KEY="groq-secret-456"):
            project = llm_project(tmp)
            state = StateStore.load(project.cfg.path("state"))
            session = FakePostSession({
                "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:generateContent": FakeJSONResponse(503, {"error": {"message": "overloaded"}}),
                "https://api.groq.com/openai/v1/chat/completions": groq_reply({"title": "از گروک"}),
            })
            service = LLMService(project.cfg, state, now=NOW, session=session)
            result = service.generate_json("sys", "user")
            self.assertEqual(result.provider, "groq")
            self.assertEqual(result.data, {"title": "از گروک"})
            self.assertEqual(state.quota_used("gemini", service.day), 1)
            self.assertEqual(state.quota_used("groq", service.day), 1)
            kinds = [event["kind"] for event in state.data["llm_events"]]
            self.assertIn("request_failed", kinds)
            self.assertIn("ok", kinds)
            groq_call = [call for call in session.calls if "groq" in call["url"]][0]
            self.assertEqual(groq_call["headers"]["Authorization"], "Bearer groq-secret-456")
            self.assertEqual(groq_call["json"]["model"], "groq-test")
            self.assertEqual(groq_call["json"]["max_tokens"], 900)
            self.assertEqual(groq_call["json"]["messages"][0]["content"], "sys")

        # Only groq token present: gemini is skipped without a request.
        with tempfile.TemporaryDirectory() as tmp, env(GROQ_API_KEY="groq-secret-456"):
            project = llm_project(tmp)
            state = StateStore.load(project.cfg.path("state"))
            session = FakePostSession({"https://api.groq.com/openai/v1/chat/completions": groq_reply({"ok": True})})
            service = LLMService(project.cfg, state, now=NOW, session=session)
            result = service.generate_json("s", "u")
            self.assertEqual(result.provider, "groq")
            self.assertEqual(len(session.calls), 1)
            self.assertEqual(state.quota_used("gemini", service.day), 0)

    def test_missing_tokens_raise_without_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env():
            project = llm_project(tmp)
            state = StateStore.load(project.cfg.path("state"))
            session = FakePostSession({})
            service = LLMService(project.cfg, state, now=NOW, session=session)
            with self.assertRaises(LLMError) as ctx:
                service.generate_json("s", "u")
            self.assertIn("no LLM provider has a token", str(ctx.exception))
            self.assertEqual(session.calls, [])
            status = {row["name"]: row for row in service.provider_status()}
            self.assertFalse(status["gemini"]["token_configured"])
            self.assertEqual(status["gemini"]["daily_limit"], 2)
            self.assertEqual(status["gemini"]["remaining_today"], 2)

    def test_daily_limit_falls_through_to_next_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(GEMINI_API_KEY="g", GROQ_API_KEY="q"):
            project = llm_project(tmp)
            state = StateStore.load(project.cfg.path("state"))
            state.quota_set("gemini", "2026-12-17", 2)  # limit reached for NOW's Tehran day
            session = FakePostSession({"https://api.groq.com/openai/v1/chat/completions": groq_reply({"ok": 1})})
            service = LLMService(project.cfg, state, now=NOW, session=session)
            self.assertEqual(service.day, "2026-12-17")
            result = service.generate_json("s", "u")
            self.assertEqual(result.provider, "groq")
            self.assertEqual(len(session.calls), 1)
            self.assertNotIn("gemini", session.calls[0]["url"])
            self.assertTrue(any(event["kind"] == "quota_exhausted" and event["provider"] == "gemini" for event in state.data["llm_events"]))
            status = {row["name"]: row for row in service.provider_status()}
            self.assertEqual(status["gemini"]["used_today"], 2)
            self.assertEqual(status["gemini"]["remaining_today"], 0)

            # Both exhausted -> error mentioning limits.
            state.quota_set("groq", "2026-12-17", 3)
            with self.assertRaises(LLMError) as ctx:
                service.generate_json("s", "u2")
            self.assertIn("daily_limit", str(ctx.exception))
            self.assertEqual(len(session.calls), 1)

    def test_invalid_json_falls_through_and_429_blocks_provider_for_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(GEMINI_API_KEY="g", GROQ_API_KEY="q"):
            project = llm_project(tmp)
            state = StateStore.load(project.cfg.path("state"))
            route_gemini = "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:generateContent"
            route_groq = "https://api.groq.com/openai/v1/chat/completions"
            session = FakePostSession({
                route_gemini: [gemini_reply("this is not json"), FakeJSONResponse(429, {"error": {"message": "too many requests"}})],
                route_groq: [groq_reply({"n": 1}), groq_reply({"n": 2}), groq_reply({"n": 3})],
            })
            service = LLMService(project.cfg, state, now=NOW, session=session)
            first = service.generate_json("s", "u1")
            self.assertEqual(first.provider, "groq")
            self.assertEqual(first.data, {"n": 1})
            self.assertTrue(any(event["kind"] == "invalid_json" for event in state.data["llm_events"]))
            self.assertEqual(state.quota_used("gemini", service.day), 1)
            self.assertEqual(state.quota_used("groq", service.day), 1)

            second = service.generate_json("s", "u2")
            self.assertEqual(second.provider, "groq")
            self.assertEqual(state.quota_used("gemini", service.day), 2)
            self.assertEqual(state.quota_used("groq", service.day), 2)
            self.assertIn("gemini", service._blocked_for_run)

            third = service.generate_json("s", "u3")
            self.assertEqual(third.provider, "groq")
            self.assertEqual(third.data, {"n": 3})
            # Gemini was blocked after 429, so only groq was called for the third request.
            gemini_calls = [call for call in session.calls if "gemini" in call["url"]]
            groq_calls = [call for call in session.calls if "groq" in call["url"]]
            self.assertEqual(len(gemini_calls), 2)
            self.assertEqual(len(groq_calls), 3)
            self.assertEqual(state.quota_used("gemini", service.day), 2)
            self.assertEqual(state.quota_used("groq", service.day), 3)

    def test_429_honors_retry_after_and_succeeds_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(GROQ_API_KEY="q"):
            project = llm_project(tmp, extra={"llm": {
                "providers": [
                    {"name": "groq", "enabled": True, "token_env": "GROQ_API_KEY", "model": "openai/gpt-oss-120b", "daily_limit": 3},
                ],
                "rate_limit_retries": 1,
                "rate_limit_max_wait_seconds": 75,
            }})
            state = StateStore.load(project.cfg.path("state"))
            route = "https://api.groq.com/openai/v1/chat/completions"
            session = FakePostSession({route: [
                FakeJSONResponse(429, {"error": {"message": (
                    "Rate limit reached for model `openai/gpt-oss-120b` in organization "
                    "`org_01ma4rj63jeepvryg7fpn7nmrv` service tier `on_demand` on tokens per minute "
                    "(TPM): Limit 8000, Used 7759, Requested 3984. Please try again in 28.0724s."
                )}}),
                groq_reply({"ok": True}),
            ]})
            service = LLMService(project.cfg, state, now=NOW, session=session)
            with patch("bot.llm.time.sleep") as sleep:
                result = service.generate_json("s", "u")
            self.assertEqual(result.provider, "groq")
            self.assertEqual(result.data, {"ok": True})
            self.assertEqual(len(session.calls), 2)
            sleep.assert_called_once()
            self.assertAlmostEqual(sleep.call_args.args[0], 28.5724)
            self.assertEqual(state.quota_used("groq", service.day), 1)
            self.assertNotIn("groq", service._blocked_for_run)
            self.assertEqual(service.provider_status()[0]["blocked_for_run"], False)

    def test_429_long_wait_skips_provider_and_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(GEMINI_API_KEY="g", GROQ_API_KEY="q"):
            project = llm_project(tmp, extra={"llm": {"rate_limit_max_wait_seconds": 75}})
            state = StateStore.load(project.cfg.path("state"))
            route_gemini = "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:generateContent"
            route_groq = "https://api.groq.com/openai/v1/chat/completions"
            session = FakePostSession({
                route_gemini: FakeJSONResponse(429, {"error": {"message": "Rate limit reached. Please try again in 120s."}}),
                route_groq: groq_reply({"fallback": True}),
            })
            service = LLMService(project.cfg, state, now=NOW, session=session)
            with patch("bot.llm.time.sleep") as sleep:
                result = service.generate_json("s", "u")
            self.assertEqual(result.provider, "groq")
            self.assertEqual(result.data, {"fallback": True})
            self.assertEqual(len(session.calls), 2)
            sleep.assert_not_called()
            self.assertIn("gemini", service._blocked_for_run)
            self.assertEqual(state.quota_used("gemini", service.day), 1)
            self.assertEqual(state.quota_used("groq", service.day), 1)

    def test_429_retries_exhausted_blocks_provider_for_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(GROQ_API_KEY="q"):
            project = llm_project(tmp, extra={"llm": {
                "providers": [
                    {"name": "groq", "enabled": True, "token_env": "GROQ_API_KEY", "model": "openai/gpt-oss-120b", "daily_limit": 3},
                ],
                "rate_limit_retries": 1,
                "rate_limit_max_wait_seconds": 75,
            }})
            state = StateStore.load(project.cfg.path("state"))
            route = "https://api.groq.com/openai/v1/chat/completions"
            limited = FakeJSONResponse(429, {"error": {"message": "Rate limit reached. Please try again in 1s."}})
            session = FakePostSession({route: [limited, limited]})
            service = LLMService(project.cfg, state, now=NOW, session=session)
            with patch("bot.llm.time.sleep") as sleep:
                with self.assertRaises(LLMError) as ctx:
                    service.generate_json("s", "u")
            self.assertIn("HTTP 429", str(ctx.exception))
            self.assertEqual(len(session.calls), 2)
            sleep.assert_called_once_with(1.5)
            self.assertIn("groq", service._blocked_for_run)
            self.assertEqual(state.quota_used("groq", service.day), 1)
            with self.assertRaises(LLMError) as blocked:
                service.generate_json("s", "u2")
            self.assertIn("blocked for this run", str(blocked.exception))
            self.assertNotIn("no LLM provider has a token", str(blocked.exception))
            self.assertEqual(len(session.calls), 2)

    def test_circuit_breaker_skips_repeatedly_failing_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(GEMINI_API_KEY="g", GROQ_API_KEY="q"):
            project = llm_project(tmp, extra={"llm": {
                "providers": [
                    {"name": "gemini", "enabled": True, "token_env": "GEMINI_API_KEY", "model": "gemini-test", "daily_limit": 10},
                    {"name": "groq", "enabled": True, "token_env": "GROQ_API_KEY", "model": "groq-test", "daily_limit": 10},
                ],
                "max_requests_per_run": 10,
                "circuit_breaker_after": 2,
            }})
            state = StateStore.load(project.cfg.path("state"))
            route_gemini = "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:generateContent"
            route_groq = "https://api.groq.com/openai/v1/chat/completions"
            session = FakePostSession({
                route_gemini: [
                    FakeJSONResponse(503, {"error": {"message": "high demand"}}),
                    FakeJSONResponse(503, {"error": {"message": "high demand"}}),
                ],
                route_groq: [groq_reply({"n": 1}), groq_reply({"n": 2}), groq_reply({"n": 3})],
            })
            service = LLMService(project.cfg, state, now=NOW, session=session)
            for i in range(1, 4):
                self.assertEqual(service.generate_json("s", f"u{i}").data, {"n": i})
            gemini_calls = [call for call in session.calls if "gemini" in call["url"]]
            groq_calls = [call for call in session.calls if "groq" in call["url"]]
            self.assertEqual(len(gemini_calls), 2)
            self.assertEqual(len(groq_calls), 3)
            self.assertIn("gemini", service._blocked_for_run)
            self.assertEqual(state.quota_used("gemini", service.day), 2)
            self.assertEqual(state.quota_used("groq", service.day), 3)

    def test_per_provider_timeout_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(GEMINI_API_KEY="g", GROQ_API_KEY="q"):
            project = llm_project(tmp, extra={"llm": {"providers": [
                {"name": "gemini", "enabled": True, "token_env": "GEMINI_API_KEY", "model": "gemini-test", "daily_limit": 3, "timeout_seconds": 12},
                {"name": "groq", "enabled": True, "token_env": "GROQ_API_KEY", "model": "groq-test", "daily_limit": 3, "timeout_seconds": 34},
            ]}})
            state = StateStore.load(project.cfg.path("state"))
            route_gemini = "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:generateContent"
            route_groq = "https://api.groq.com/openai/v1/chat/completions"
            session = FakePostSession({
                route_gemini: [gemini_reply({"ok": 1}), FakeJSONResponse(503, {"error": {"message": "overloaded"}})],
                route_groq: groq_reply({"ok": 2}),
            })
            service = LLMService(project.cfg, state, now=NOW, session=session)
            self.assertEqual(service.generate_json("s", "u1").provider, "gemini")
            self.assertEqual(service.generate_json("s", "u2").provider, "groq")
            self.assertEqual(session.calls[0]["timeout"], 12.0)
            self.assertEqual(session.calls[1]["timeout"], 12.0)
            self.assertEqual(session.calls[2]["timeout"], 34.0)

    def test_network_error_and_malformed_provider_body(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(GEMINI_API_KEY="g", GROQ_API_KEY="q"):
            project = llm_project(tmp)
            state = StateStore.load(project.cfg.path("state"))
            route_gemini = "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:generateContent"
            route_groq = "https://api.groq.com/openai/v1/chat/completions"
            session = FakePostSession({route_gemini: requests.Timeout("timeout"), route_groq: groq_reply({"ok": True})})
            service = LLMService(project.cfg, state, now=NOW, session=session)
            result = service.generate_json("s", "u")
            self.assertEqual(result.provider, "groq")
            failed = [event for event in state.data["llm_events"] if event["kind"] == "request_failed"]
            self.assertTrue(failed)
            self.assertIn("network error", failed[0]["message"])
            self.assertNotIn("g", failed[0]["message"].replace("gemini", ""))  # no token leakage

        with tempfile.TemporaryDirectory() as tmp, env(GEMINI_API_KEY="g"):
            project = llm_project(tmp, extra={"llm": {"providers": [
                {"name": "gemini", "enabled": True, "token_env": "GEMINI_API_KEY", "model": "gemini-test", "daily_limit": 0}
            ]}})
            state = StateStore.load(project.cfg.path("state"))
            route_gemini = "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:generateContent"
            for bad in (FakeJSONResponse(200, {"candidates": []}), FakeJSONResponse(200, {"promptFeedback": {"blockReason": "SAFETY"}}), FakeJSONResponse(200, text="not-json")):
                session = FakePostSession({route_gemini: bad})
                service = LLMService(project.cfg, state, now=NOW, session=session)
                with self.assertRaises(LLMError):
                    service.generate_json("s", f"u-{id(bad)}")

    def test_max_requests_per_run_and_dry_run_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(GEMINI_API_KEY="g", GROQ_API_KEY="q"):
            project = llm_project(tmp, extra={"llm": {"max_requests_per_run": 1}})
            state = StateStore.load(project.cfg.path("state"))
            route_gemini = "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:generateContent"
            session = FakePostSession({route_gemini: [gemini_reply({"a": 1}), gemini_reply({"a": 2})]})
            service = LLMService(project.cfg, state, now=NOW, session=session)
            service.generate_json("s", "u1")
            with self.assertRaises(LLMError) as ctx:
                service.generate_json("s", "u2")
            self.assertIn("max_requests_per_run", str(ctx.exception))
            self.assertEqual(len(session.calls), 1)

        with tempfile.TemporaryDirectory() as tmp, env(GEMINI_API_KEY="g"):
            project = llm_project(tmp)
            state = StateStore.load(project.cfg.path("state"))
            service = LLMService(project.cfg, state, now=NOW, dry_run=True, session=None)
            with self.assertRaises(LLMError) as ctx:
                service.generate_json("s", "u")
            self.assertIn("dry-run", str(ctx.exception))
            self.assertEqual(state.quota_used("gemini", service.day), 0)

            # With an explicitly injected client, dry-run tests may exercise the service.
            route_gemini = "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:generateContent"
            session = FakePostSession({route_gemini: gemini_reply({"ok": True})})
            preview_service = LLMService(project.cfg, state, now=NOW, dry_run=True, session=session)
            result = preview_service.generate_json("s", "u-preview")
            self.assertEqual(result.data, {"ok": True})

    def test_unknown_provider_uses_openai_compatible_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(OPENROUTER_API_KEY="or-key"):
            project = llm_project(tmp, extra={"llm": {"providers": [
                {"name": "openrouter", "enabled": True, "token_env": "OPENROUTER_API_KEY", "model": "some/model", "daily_limit": 0}
            ]}})
            state = StateStore.load(project.cfg.path("state"))
            session = FakePostSession({"https://openrouter.ai/api/v1/chat/completions": groq_reply({"via": "openrouter"})})
            service = LLMService(project.cfg, state, now=NOW, session=session)
            result = service.generate_json("s", "u")
            self.assertEqual(result.provider, "openrouter")
            self.assertEqual(result.data, {"via": "openrouter"})
            call = session.calls[0]
            self.assertEqual(call["headers"]["X-Title"], "Lumina")
            self.assertEqual(call["json"]["model"], "some/model")

    def test_enabled_false_provider_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, env(GEMINI_API_KEY="g"):
            project = llm_project(tmp, extra={"llm": {"providers": [
                {"name": "gemini", "enabled": False, "token_env": "GEMINI_API_KEY", "model": "m", "daily_limit": 0}
            ]}})
            state = StateStore.load(project.cfg.path("state"))
            session = FakePostSession({})
            service = LLMService(project.cfg, state, now=NOW, session=session)
            with self.assertRaises(LLMError):
                service.generate_json("s", "u")
            self.assertEqual(session.calls, [])


if __name__ == "__main__":
    unittest.main()
