"""Instagram publisher (assisted mode by default + Graph API mode).

⚠️ VERIFY AGAINST META GRAPH API DOCS BEFORE ENABLING API MODE:
  https://developers.facebook.com/docs/instagram-platform

Two modes (``platforms.instagram.mode``):

* ``assisted`` (default): Lumina never calls Instagram. The publish pipeline
  builds a ready-to-paste pack (caption + media list) and sends it to the admin
  chat/dashboard. No token or public URL is needed. Instagram requires at least
  one image, so attach the rendered card from ``data/assisted`` pack's media.
* ``api``: for a professional (Business/Creator) account linked to a Facebook
  page. Uses the Graph API:

    POST {base_url}/{ig_user_id}/media         (image_url, caption)
    POST {base_url}/{ig_user_id}/media         (carousel child items)
    POST {base_url}/{ig_user_id}/media         (media_type=CAROUSEL, children, caption)
    POST {base_url}/{ig_user_id}/media_publish (creation_id)

  ``INSTAGRAM_ACCESS_TOKEN`` is sent as ``access_token`` (never logged or put
  in error messages). ``image_base_url`` is required in API mode: local files
  under the project root (e.g. ``media/generated/...``) are mapped to
  ``<image_base_url>/<relative-path>``, so the prefix must be publicly
  reachable (for example a raw GitHub URL of this repository). Media items
  that already have an http(s) ``url`` are used directly.

Dedicated rules (bot/platforms/rules.py): plain caption up to 2200 chars,
trimmed at a word boundary; links are not clickable -> warning; hashtags kept.
At least one public image URL is required; missing media is a FormatError in
API mode. Container polling is off by default (``container_poll_attempts``).
"""

from __future__ import annotations

import logging
import time
from typing import Any

from bot.config import Config, deep_merge
from bot.errors import FormatError, PlatformConfigError, PlatformError
from bot.models import Post, Variant, effective_media
from bot.platforms.base import Formatted, Publisher, SendResult
from bot.platforms.http import JsonHttpClient
from bot.platforms.rules import format_instagram_caption, media_public_url
from bot.utils import is_http_url

log = logging.getLogger(__name__)


class InstagramPublisher(Publisher):
    name = "instagram"
    DEFAULT_BASE_URL = "https://graph.facebook.com/v21.0"
    DEFAULT_TOKEN_ENV = "INSTAGRAM_ACCESS_TOKEN"
    DEFAULT_USER_ID_ENV = "INSTAGRAM_USER_ID"
    DEFAULT_FEATURES: dict[str, Any] = {"carousel": True, "max_carousel": 10}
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
        self.mode = str(self.pcfg.get("mode") or "assisted").strip().lower()
        self.ig_user_id = (
            str(self.pcfg.get("ig_user_id") or self.pcfg.get("user_id") or "").strip()
            or cfg.secret(self.DEFAULT_USER_ID_ENV)
        )
        self.base_url = str(self.pcfg.get("base_url") or self.DEFAULT_BASE_URL).strip().rstrip("/")
        self.image_base_url = str(self.pcfg.get("image_base_url") or "").strip()
        try:
            self.max_message_chars = max(1, min(2200, int(self.pcfg.get("max_message_chars") or 2200)))
        except (TypeError, ValueError):
            self.max_message_chars = 2200
        self.signature = str(cfg.get("channel.signature") or "")
        self.features = deep_merge(self.DEFAULT_FEATURES, self.pcfg.get("features") or {})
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

    def assisted_mode(self) -> bool:
        # Explicit mode field: default is assisted.
        if self.mode == "assisted":
            return True
        return super().assisted_mode()

    # -- validation -------------------------------------------------------
    def validate(self) -> list[str]:
        problems: list[str] = []
        if self.mode not in ("assisted", "api"):
            problems.append(f"mode must be 'assisted' or 'api' (got {self.mode!r})")
        if not self.base_url.startswith(("http://", "https://")):
            problems.append(f"base_url is invalid: {self.base_url!r}")
        raw_max = self.pcfg.get("max_message_chars")
        try:
            raw_int = int(raw_max if raw_max is not None else 2200)
            if not 1 <= raw_int <= 2200:
                problems.append("max_message_chars must be between 1 and 2200 for Instagram")
        except (TypeError, ValueError):
            problems.append("max_message_chars must be an integer")
        if self.image_base_url and not is_http_url(self.image_base_url):
            problems.append(f"image_base_url must be an http(s) URL (got {self.image_base_url!r})")
        try:
            max_carousel = int(self.features.get("max_carousel") or 10)
            if not 2 <= max_carousel <= 10:
                problems.append("features.max_carousel must be between 2 and 10")
        except (TypeError, ValueError):
            problems.append("features.max_carousel must be an integer")
        if self.mode == "api":
            if not self.token:
                problems.append(f"{self.token_env} is not set (Instagram Graph API access token)")
            if not self.ig_user_id:
                problems.append("ig_user_id is empty (set ${INSTAGRAM_USER_ID} or platforms.instagram.ig_user_id)")
            if not self.image_base_url:
                problems.append("image_base_url is required in api mode (public URL prefix for rendered media)")
        return problems

    # -- planning ---------------------------------------------------------
    def _media_urls(self, post: Post, variant: Variant) -> tuple[list[str], list[str]]:
        urls: list[str] = []
        warnings: list[str] = []
        for item in effective_media(post, variant):
            if not isinstance(item, dict):
                continue
            raw_url = str(item.get("url") or "").strip()
            if is_http_url(raw_url):
                if raw_url not in urls:
                    urls.append(raw_url)
                continue
            raw_path = str(item.get("path") or "").strip()
            if not raw_path:
                continue
            path = raw_path
            from pathlib import Path

            candidate = Path(raw_path)
            if not candidate.is_absolute():
                candidate = self.cfg.root / candidate
            if not candidate.exists():
                warnings.append(f"media file missing, skipped: {raw_path}")
                continue
            if not self.image_base_url:
                warnings.append(
                    f"media {raw_path} has no public URL (set platforms.instagram.image_base_url or use assisted mode)"
                )
                continue
            public_url = media_public_url(self.cfg, self.image_base_url, raw_path)
            if not public_url:
                warnings.append(f"media path is outside the project root, skipped: {raw_path}")
                continue
            if public_url not in urls:
                urls.append(public_url)
        return urls, warnings

    def format(self, post: Post, variant: Variant) -> Formatted:
        caption, warnings = format_instagram_caption(
            post, variant, limit=self.max_message_chars, signature=self.signature,
        )
        urls, media_warnings = self._media_urls(post, variant)
        warnings.extend(media_warnings)
        parts: list[dict[str, Any]] = []
        if urls:
            kind = "image"
            if len(urls) > 1:
                if bool(self.features.get("carousel", True)):
                    kind = "carousel"
                    try:
                        max_items = max(2, min(10, int(self.features.get("max_carousel") or 10)))
                    except (TypeError, ValueError):
                        max_items = 10
                    if len(urls) > max_items:
                        warnings.append(f"carousel trimmed to {max_items} images")
                        urls = urls[:max_items]
                else:
                    warnings.append("carousel is disabled; only the first image is used")
                    urls = urls[:1]
            parts.append({"kind": kind, "urls": list(urls)})
        else:
            warnings.append("Instagram requires at least one image with a public URL")
        parts.append({"kind": "caption", "text": caption})
        return Formatted(platform=self.name, plain=caption, parts=parts, warnings=warnings)

    # -- API helpers ------------------------------------------------------
    def _data_url(self, path: str) -> str:
        return f"{self.base_url}/{str(path).lstrip('/')}"

    def _post(self, path: str, payload: dict[str, Any]) -> Any:
        body = dict(payload)
        body["access_token"] = self.token
        return self.client.request(
            "POST",
            self._data_url(path),
            data=body,
            retry=True,
            op=f"POST /{path}",
        )

    def _get(self, path: str, params: dict[str, Any]) -> Any:
        query = dict(params)
        query["access_token"] = self.token
        return self.client.request(
            "GET",
            self._data_url(path),
            params=query,
            retry=True,
            op=f"GET /{path}",
        )

    @staticmethod
    def _extract_id(result: Any, what: str) -> str:
        if isinstance(result, dict):
            value = str(result.get("id") or "").strip()
            if value:
                return value
        raise FormatError(f"instagram: {what} response had no id")

    def _wait_container(self, container_id: str) -> str:
        try:
            attempts = max(0, int(self.pcfg.get("container_poll_attempts") or 0))
        except (TypeError, ValueError):
            attempts = 0
        if attempts <= 0:
            return ""
        try:
            delay = max(0.0, float(self.pcfg.get("container_poll_seconds") or 0))
        except (TypeError, ValueError):
            delay = 0.0
        last_status = ""
        for index in range(attempts):
            if index and delay:
                time.sleep(delay)
            result = self._get(container_id, {"fields": "status_code"})
            last_status = str(result.get("status_code") or "").upper() if isinstance(result, dict) else ""
            if last_status in ("FINISHED", "PUBLISHED"):
                return ""
            if last_status in ("ERROR", "EXPIRED"):
                raise FormatError(f"instagram: media container {container_id} ended with status {last_status}")
        return f"media container status was {last_status or 'unknown'} after {attempts} poll(s)"

    # -- send -------------------------------------------------------------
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
            raise PlatformConfigError(f"{self.name}: mode is assisted; pipeline should build a manual pack")
        plan = self.format(post, variant)
        image_part = next((part for part in plan.parts if part.get("kind") in ("image", "carousel")), None)
        caption_part = next((part for part in plan.parts if part.get("kind") == "caption"), None)
        if image_part is None or not image_part.get("urls"):
            raise FormatError(
                f"{self.name}: at least one image with a public URL is required "
                "(render media, set image_base_url, or use mode: assisted)"
            )
        caption = str((caption_part or {}).get("text") or plan.plain or "")
        urls = list(image_part.get("urls") or [])
        warnings = list(plan.warnings)
        container_ids: list[str] = []
        if len(urls) == 1:
            created = self._post(f"{self.ig_user_id}/media", {"image_url": urls[0], "caption": caption})
            container_id = self._extract_id(created, "container creation")
            meta_parts = ["image", "caption"]
        else:
            for url in urls:
                child = self._post(
                    f"{self.ig_user_id}/media",
                    {"image_url": url, "is_carousel_item": "true"},
                )
                container_ids.append(self._extract_id(child, "carousel item creation"))
            parent = self._post(
                f"{self.ig_user_id}/media",
                {
                    "media_type": "CAROUSEL",
                    "children": ",".join(container_ids),
                    "caption": caption,
                },
            )
            container_id = self._extract_id(parent, "carousel container creation")
            meta_parts = ["carousel", "caption"]
        wait_warning = self._wait_container(container_id)
        if wait_warning:
            warnings.append(wait_warning)
        published = self._post(f"{self.ig_user_id}/media_publish", {"creation_id": container_id})
        media_id = self._extract_id(published, "media_publish")
        return SendResult(
            ok=True,
            external_id=media_id,
            message="ok",
            meta={
                "parts": meta_parts,
                "warnings": warnings,
                "container_id": container_id,
                "carousel_children": container_ids if len(container_ids) > 1 else [],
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
            result = self._get(self.ig_user_id, {"fields": "id,username"})
        except PlatformError as exc:
            return {
                "ok": False,
                "error_kind": exc.kind,
                "message": str(exc)[:300],
                "latency_ms": int((time.monotonic() - started) * 1000),
                "details": {},
            }
        latency = int((time.monotonic() - started) * 1000)
        data = result if isinstance(result, dict) else {}
        return {
            "ok": True,
            "error_kind": "",
            "message": "ok",
            "latency_ms": latency,
            "details": {
                "id": str(data.get("id") or ""),
                "username": str(data.get("username") or ""),
                "mode": "api",
            },
        }
