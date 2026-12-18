"""X (Twitter) publisher.

⚠️ VERIFY AGAINST CURRENT X API DOCS BEFORE ENABLING:
  https://docs.x.com  (X API v2)

Assumptions isolated in this adapter + config.yaml:

1. Posting uses ``POST {base_url}/tweets`` with JSON ``{"text": "..."}`` and
   header ``Authorization: Bearer <X_API_TOKEN>``. ``X_API_TOKEN`` must be an
   OAuth 2.0 user access token with write permission (``tweet.write``).
2. Healthcheck uses ``GET {base_url}/users/me``.
3. Free-tier X API access is very limited and quotas change; ``focus_language``
   (default ``en``) keeps X to one language so quota is not wasted on every
   Persian post. ``platforms.x.max_message_chars`` is capped at 280.
4. Dedicated rules (bot/platforms/rules.py): plain text only, URLs count as 23
   characters. With ``threads_enabled`` (default true) a long post becomes a
   thread of up to ``max_thread_parts`` tweets (each ≤ 280 weighted chars);
   follow-up tweets are posted as replies via ``reply.in_reply_to_tweet_id``.
   With threads disabled, long posts are shortened at a word boundary with
   "…" while keeping the source/CTA URL when it fits. This adapter is
   text-only; media is never uploaded (it stays listed in assisted packs).
5. ``monthly_post_limit`` (default 450 tweets/month) is enforced by the
   pipeline using state.json usage counters; when reached, the variant falls
   back to an assisted pack instead of calling X.
6. ``mode: assisted`` in config is supported by the pipeline for any platform:
   posts become ready-to-paste packs without calling X.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from bot.config import Config, deep_merge
from bot.errors import FormatError, PartialSendError, PlatformConfigError, PlatformError
from bot.models import Post, Variant, effective_media
from bot.platforms.base import Formatted, Publisher, SendResult
from bot.platforms.http import JsonHttpClient
from bot.platforms.rules import X_URL_WEIGHT, format_x_for_platform, format_x_text, format_x_thread, x_weighted_len
from bot.utils import escape_html

log = logging.getLogger(__name__)


class XPublisher(Publisher):
    name = "x"
    DEFAULT_BASE_URL = "https://api.x.com/2"
    DEFAULT_TOKEN_ENV = "X_API_TOKEN"
    DEFAULT_GEO_BLOCK: dict[str, Any] = {
        "enabled": False,
        "status_codes": [403, 451],
        "keywords": ["geo", "region", "country", "blocked", "not available", "access denied", "forbidden"],
        "connection_errors_are_geo": False,
        "non_json_forbidden_is_geo": False,
    }

    def __init__(self, cfg: Config, dry_run: bool = False) -> None:
        super().__init__(cfg, dry_run=dry_run)
        self.pcfg = cfg.platform_cfg(self.name)
        self.token_env = str(self.pcfg.get("token_env") or self.DEFAULT_TOKEN_ENV).strip()
        self.token = cfg.secret(self.token_env)
        self.base_url = str(self.pcfg.get("base_url") or self.DEFAULT_BASE_URL).strip().rstrip("/")
        try:
            self.max_message_chars = max(1, min(280, int(self.pcfg.get("max_message_chars") or 280)))
        except (TypeError, ValueError):
            self.max_message_chars = 280
        self.focus_language = str(self.pcfg.get("focus_language") or "").strip().lower()
        raw_threads = self.pcfg.get("threads_enabled", True)
        if isinstance(raw_threads, str):
            self.threads_enabled = raw_threads.strip().lower() not in ("0", "false", "no", "off")
        else:
            self.threads_enabled = bool(raw_threads)
        try:
            self.max_thread_parts = max(1, min(10, int(self.pcfg.get("max_thread_parts") or 4)))
        except (TypeError, ValueError):
            self.max_thread_parts = 4
        try:
            self.monthly_post_limit = max(0, int(self.pcfg.get("monthly_post_limit") or 0))
        except (TypeError, ValueError):
            self.monthly_post_limit = 0
        self.signature = str(cfg.get("channel.signature") or "")
        self.geo_block = deep_merge(self.DEFAULT_GEO_BLOCK, self.pcfg.get("geo_block") or {})
        try:
            max_attempts = max(1, int(self.pcfg.get("retry_attempts") or 2))
        except (TypeError, ValueError):
            max_attempts = 2
        try:
            timeout = float(self.pcfg.get("timeout_seconds") or 30)
        except (TypeError, ValueError):
            timeout = 30.0
        self.client = JsonHttpClient(
            label=self.name,
            dry_run=dry_run,
            geo_block=self.geo_block,
            timeout=timeout,
            max_attempts=max_attempts,
            base_delay=1.0,
            max_delay=10.0,
        )

    # -- validation -------------------------------------------------------
    def validate(self) -> list[str]:
        problems: list[str] = []
        if not self.assisted_mode() and not self.token:
            problems.append(f"{self.token_env} is not set (X API user access token)")
        if not self.base_url.startswith(("http://", "https://")):
            problems.append(f"base_url is invalid: {self.base_url!r}")
        raw_max = self.pcfg.get("max_message_chars")
        try:
            raw_int = int(raw_max if raw_max is not None else 280)
            if not 1 <= raw_int <= 280:
                problems.append("max_message_chars must be between 1 and 280 for X")
        except (TypeError, ValueError):
            problems.append("max_message_chars must be an integer")
        raw_parts = self.pcfg.get("max_thread_parts")
        if raw_parts is not None:
            try:
                parts_int = int(raw_parts)
                if not 1 <= parts_int <= 10:
                    problems.append("max_thread_parts must be between 1 and 10 for X")
            except (TypeError, ValueError):
                problems.append("max_thread_parts must be an integer")
        raw_limit = self.pcfg.get("monthly_post_limit")
        if raw_limit is not None:
            try:
                if int(raw_limit) < 0:
                    problems.append("monthly_post_limit must be 0 or a positive integer")
            except (TypeError, ValueError):
                problems.append("monthly_post_limit must be an integer")
        return problems

    # -- planning ---------------------------------------------------------
    def format(self, post: Post, variant: Variant) -> Formatted:
        if self.threads_enabled and self.max_thread_parts > 1:
            parts_text, warnings = format_x_thread(
                post, variant, limit=self.max_message_chars,
                max_parts=self.max_thread_parts, signature=self.signature,
            )
        else:
            single, warnings = format_x_text(
                post, variant, limit=self.max_message_chars, signature=self.signature,
            )
            parts_text = [single] if single.strip() else []
        media = [item for item in effective_media(post, variant) if isinstance(item, dict)]
        if media:
            warnings.append(
                "media skipped: this X adapter sends text only; attach images manually or use assisted mode"
            )
        parts_text = [str(text) for text in parts_text if str(text).strip()]
        if not parts_text:
            warnings.append("post is empty")
            return Formatted(platform=self.name, plain="", parts=[], warnings=warnings)
        return Formatted(
            platform=self.name,
            plain="\n\n".join(parts_text),
            parts=[{"kind": "text", "text": text} for text in parts_text],
            warnings=warnings,
        )

    # -- send -------------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }

    @staticmethod
    def _tweet_id(result: Any) -> str:
        if isinstance(result, dict):
            inner = result.get("data") if isinstance(result.get("data"), dict) else result
            if isinstance(inner, dict):
                return str(inner.get("id") or "").strip()
        return ""

    def send(self, post: Post, variant: Variant) -> SendResult:
        if self.dry_run:
            plan = self.format(post, variant)
            return SendResult(
                ok=True,
                external_id="dry-run",
                message="dry-run",
                meta={"parts": [part["kind"] for part in plan.parts], "warnings": list(plan.warnings)},
            )
        problems = self.validate()
        if problems:
            raise PlatformConfigError(f"{self.name}: " + "; ".join(problems))
        if self.assisted_mode():
            raise PlatformConfigError(f"{self.name}: platform is in assisted mode; pipeline should build a pack")
        plan = self.format(post, variant)
        parts = [str(part.get("text") or "") for part in plan.parts if str(part.get("text") or "").strip()]
        if not parts or not plan.plain.strip():
            raise FormatError(f"{self.name}: post is empty")
        if len(parts) == 1 and x_weighted_len(parts[0]) > self.max_message_chars:
            raise FormatError(f"{self.name}: tweet exceeds {self.max_message_chars} weighted characters")
        tweet_ids: list[str] = []
        previous_id = ""
        for index, text in enumerate(parts, start=1):
            body: dict[str, Any] = {"text": text}
            if previous_id:
                body["reply"] = {"in_reply_to_tweet_id": previous_id}
            try:
                result = self.client.request(
                    "POST",
                    f"{self.base_url}/tweets",
                    json_body=body,
                    headers=self._headers(),
                    retry=True,
                    op="POST /tweets",
                )
            except PlatformError as exc:
                if index == 1:
                    raise
                root = tweet_ids[0] if tweet_ids else ""
                raise PartialSendError(
                    f"{self.name}: thread partially published ({len(tweet_ids)}/{len(parts)} tweets, root id {root or 'unknown'}): {exc}",
                    detail=f"partial_ids={','.join(tweet_ids)}",
                ) from exc
            tweet_id = self._tweet_id(result)
            tweet_ids.append(tweet_id)
            previous_id = tweet_id
            if not tweet_id and index < len(parts):
                root = tweet_ids[0] if tweet_ids else ""
                raise PartialSendError(
                    f"{self.name}: thread reply id missing after part {index}/{len(parts)} (root id {root or 'unknown'})",
                    detail=f"partial_ids={','.join(tweet_ids)}",
                )
        root_id = tweet_ids[0] if tweet_ids else ""
        return SendResult(
            ok=True,
            external_id=root_id or "sent",
            message="ok",
            meta={
                "parts": ["text"] * len(parts),
                "warnings": list(plan.warnings),
                "url": f"https://x.com/i/web/status/{root_id}" if root_id else "",
                "tweet_ids": [tid for tid in tweet_ids if tid],
                "thread_length": len(parts),
                "requests": len(parts),
            },
        )

    # -- health -----------------------------------------------------------
    def healthcheck(self) -> dict[str, Any]:
        started = time.monotonic()
        if self.dry_run:
            return {"ok": True, "error_kind": "", "message": "dry-run", "latency_ms": 0, "details": {"dry_run": True}}
        if self.assisted_mode():
            return {
                "ok": True,
                "error_kind": "",
                "message": "assisted mode (manual publishing, no API call)",
                "latency_ms": 0,
                "details": {"mode": "assisted"},
            }
        problems = self.validate()
        if problems:
            return {"ok": False, "error_kind": "config", "message": "; ".join(problems), "latency_ms": 0, "details": {}}
        try:
            result = self.client.request(
                "GET",
                f"{self.base_url}/users/me",
                headers=self._headers(),
                retry=True,
                op="GET /users/me",
            )
        except PlatformError as exc:
            return {
                "ok": False,
                "error_kind": exc.kind,
                "message": str(exc)[:300],
                "latency_ms": int((time.monotonic() - started) * 1000),
                "details": {},
            }
        latency = int((time.monotonic() - started) * 1000)
        data = result.get("data") if isinstance(result, dict) and isinstance(result.get("data"), dict) else result
        data = data if isinstance(data, dict) else {}
        return {
            "ok": True,
            "error_kind": "",
            "message": "ok",
            "latency_ms": latency,
            "details": {
                "user_id": str(data.get("id") or ""),
                "username": str(data.get("username") or ""),
                "name": str(data.get("name") or ""),
            },
        }


__all__ = ["XPublisher", "format_x_text", "format_x_thread", "format_x_for_platform", "x_weighted_len", "X_URL_WEIGHT", "escape_html"]
