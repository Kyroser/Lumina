"""Generic Telegram-like Bot API transport + publisher.

Telegram and Bale (and later Eitaa/Rubika if they expose a compatible API)
share one implementation here. Platform differences are only:

  * base URL / token env / channel env / feature flags  -> subclasses
  * geo-block heuristics (config: platforms.<name>.geo_block)

Everything uncertain about a third-party Bot API clone is a config switch
documented in the subclass, never assumed silently.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

import requests

from bot.config import Config, deep_merge
from bot.errors import (
    AuthError,
    FormatError,
    GeoBlockedError,
    PlatformConfigError,
    PlatformError,
    RateLimitedError,
    TransientError,
)
from bot.models import (
    STATUS_QUEUED,
    Post,
    Variant,
    effective_blocks,
    effective_hashtags,
    effective_media,
    effective_title,
)
from bot.platforms.base import Formatted, Publisher, SendResult
from bot.rendering import render_html, render_plain, split_html
from bot.utils import escape_html, retry_call, strip_html, truncate_html_visible, visible_len

log = logging.getLogger(__name__)

METHOD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
MIME_BY_SUFFIX = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}


# ---------------------------------------------------------------------------
# Geo-block / error classification (pure function -> easy to unit test)
# ---------------------------------------------------------------------------
# Standard Bot API 403 descriptions that mean "token / admin rights problem",
# NOT "this server's IP is geo-blocked". Checked before the geo keywords so a
# word like "blocked" in "bot was blocked by the user" is never misread.
AUTH_403_PATTERNS = (
    "bot was blocked by the user",
    "bot is not a member",
    "not enough rights",
    "need administrator rights",
    "chat not found",
    "user is deactivated",
    "bot was kicked",
    "have no rights",
    "not the creator",
)


def classify_http_error(
    status_code: int,
    body_text: str,
    geo_block: dict[str, Any] | None,
    label: str,
    method: str = "",
) -> PlatformError:
    """Turn an HTTP failure into a classified PlatformError.

    Bot API JSON envelopes ({"ok": false, "error_code": ...}) are recognised
    and classified precisely. Anything else (HTML block page, proxy message)
    is treated with the configured geo-block heuristics:
      * status in geo_block.status_codes and geo_block.enabled and
        (non_json_forbidden_is_geo OR a keyword appears in the body)
        -> GeoBlockedError
      * other 403 non-API responses -> TransientError (retry later)
    """
    geo = geo_block or {}
    enabled = bool(geo.get("enabled"))
    try:
        status_codes = {int(code) for code in (geo.get("status_codes") or [403, 451])}
    except (TypeError, ValueError):
        status_codes = {403, 451}
    keywords = [str(keyword).lower() for keyword in (geo.get("keywords") or [])]
    body = str(body_text or "")
    lowered = body[:4000].lower()
    where = f"{label} {method}".strip()

    payload: dict[str, Any] | None = None
    try:
        parsed = json.loads(body) if body.strip() else None
        if isinstance(parsed, dict):
            payload = parsed
    except (ValueError, TypeError):
        payload = None

    if payload is not None and "ok" in payload:
        try:
            code = int(payload.get("error_code") or status_code or 0)
        except (TypeError, ValueError):
            code = int(status_code or 0)
        description = str(payload.get("description") or "unknown error")
        desc_lower = description.lower()
        if code == 429:
            retry_after: float | None = None
            parameters = payload.get("parameters")
            if isinstance(parameters, dict) and parameters.get("retry_after") is not None:
                try:
                    retry_after = float(parameters["retry_after"])
                except (TypeError, ValueError):
                    retry_after = None
            return RateLimitedError(f"{where}: rate limited ({description[:200]})", retry_after=retry_after)
        if code >= 500:
            return TransientError(f"{where}: server error {code}: {description[:200]}")
        standard_auth_403 = code == 403 and any(pattern in desc_lower for pattern in AUTH_403_PATTERNS)
        if (
            code in status_codes
            and enabled
            and keywords
            and not standard_auth_403
            and any(keyword in desc_lower for keyword in keywords)
        ):
            return GeoBlockedError(f"{where}: looks geo-blocked ({code}: {description[:200]})")
        if code == 401:
            return AuthError(f"{where}: unauthorized — check the bot token ({description[:180]})")
        if code == 403:
            return AuthError(
                f"{where}: forbidden — is the bot an administrator of the channel? ({description[:180]})"
            )
        if code == 404:
            return PlatformConfigError(
                f"{where}: not found — check channel_id and base_url ({description[:180]})"
            )
        return FormatError(f"{where}: rejected ({code}): {description[:300]}")

    # Anything that is not a Bot API envelope (block page, proxy error, ...)
    if status_code in status_codes and enabled:
        keyword_hit = any(keyword in lowered for keyword in keywords)
        if bool(geo.get("non_json_forbidden_is_geo")) or keyword_hit:
            snippet = " ".join(body.split())[:160]
            return GeoBlockedError(f"{where}: HTTP {status_code} block page — runner IP may be geo-blocked ({snippet!r})")
    if status_code == 403:
        return TransientError(f"{where}: unexpected HTTP 403 (non-API response); will retry later")
    if status_code == 429:
        return RateLimitedError(f"{where}: HTTP 429")
    if status_code >= 500:
        return TransientError(f"{where}: HTTP {status_code}")
    if 400 <= status_code < 500:
        snippet = " ".join(body.split())[:200]
        return FormatError(f"{where}: HTTP {status_code}: {snippet}")
    return FormatError(f"{where}: unexpected HTTP {status_code}: {body[:200]}")


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------
class BotApiClient:
    """Minimal Bot API HTTP client (requests only)."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        label: str = "botapi",
        dry_run: bool = False,
        geo_block: dict[str, Any] | None = None,
        timeout: float = 30.0,
        max_attempts: int = 2,
        base_delay: float = 2.0,
        max_delay: float = 20.0,
        session: Any = None,
    ) -> None:
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.token = str(token or "").strip()
        self.label = label
        self.dry_run = bool(dry_run)
        self.geo_block = dict(geo_block or {})
        self.timeout = float(timeout)
        self.max_attempts = max(1, int(max_attempts))
        self.base_delay = float(base_delay)
        self.max_delay = float(max_delay)
        self.session = session if session is not None else requests

    # -- low level --------------------------------------------------------
    def _url(self, method: str) -> str:
        # Base URLs are configured as the prefix before the token,
        # e.g. "https://api.telegram.org/bot" -> ".../bot<token>/sendMessage".
        return f"{self.base_url}{self.token}/{method}"

    def _dry_result(self, method: str, payload: dict[str, Any]) -> Any:
        if method == "getUpdates":
            return []
        if method == "getMe":
            return {"id": 0, "is_bot": True, "username": f"dry-run-{self.label}-bot"}
        if method == "getChat":
            return {"id": payload.get("chat_id", 0), "type": "channel", "title": "dry-run channel"}
        if method == "getChatMember":
            return {"status": "administrator", "can_post_messages": True}
        if method == "sendPoll":
            return {"message_id": 0, "poll": {"id": "dry-run-poll"}}
        if method == "sendMediaGroup":
            return [{"message_id": 0}]
        if method in ("sendMessage", "sendPhoto"):
            return {"message_id": 0}
        return {"ok": True}

    def _post_once(self, url: str, payload: dict[str, Any], files_spec: dict[str, tuple[str, str]] | None) -> Any:
        try:
            if files_spec:
                handles: list[Any] = []
                files: dict[str, Any] = {}
                try:
                    for field, (file_path, mime) in files_spec.items():
                        path = Path(file_path)
                        if not path.exists():
                            raise FormatError(f"{self.label}: media file not found: {file_path}")
                        handle = path.open("rb")
                        handles.append(handle)
                        files[field] = (path.name, handle, mime)
                    data = {
                        key: (json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value))
                        for key, value in payload.items()
                        if value is not None
                    }
                    response = self.session.post(url, data=data, files=files, timeout=self.timeout)
                finally:
                    for handle in handles:
                        try:
                            handle.close()
                        except OSError:
                            pass
            else:
                response = self.session.post(url, json=payload, timeout=self.timeout)
        except PlatformError:
            raise
        except requests.exceptions.RequestException as exc:
            self._raise_for_network(exc)
            raise  # pragma: no cover - _raise_for_network always raises
        return response

    def _raise_for_network(self, exc: BaseException) -> None:
        # ConnectTimeout is a subclass of both ConnectionError and Timeout.
        connection_like = isinstance(
            exc,
            (requests.exceptions.ConnectionError, requests.exceptions.SSLError, requests.exceptions.ConnectTimeout),
        )
        if connection_like and self.geo_block.get("enabled") and self.geo_block.get("connection_errors_are_geo"):
            raise GeoBlockedError(
                f"{self.label}: connection failed ({type(exc).__name__}) — this runner's IP may be geo-blocked: {exc}"
            ) from exc
        raise TransientError(f"{self.label}: network error ({type(exc).__name__}): {exc}") from exc

    def _parse_response(self, method: str, response: Any) -> Any:
        status = int(getattr(response, "status_code", 0) or 0)
        text = str(getattr(response, "text", "") or "")
        try:
            data = response.json()
        except ValueError:
            data = None
        if isinstance(data, dict) and "ok" in data:
            if bool(data.get("ok")) and status < 400:
                result = data.get("result")
                return result if result is not None else {}
            raise classify_http_error(status, text, self.geo_block, self.label, method=method)
        if 200 <= status < 300:
            if isinstance(data, (dict, list)):
                return data
            raise FormatError(f"{self.label} {method}: HTTP {status} with a non-JSON body")
        raise classify_http_error(status, text, self.geo_block, self.label, method=method)

    def call(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        files_spec: dict[str, tuple[str, str]] | None = None,
        retry: bool = True,
        attempts: int | None = None,
    ) -> Any:
        if not METHOD_RE.match(str(method or "")):
            raise PlatformConfigError(f"{self.label}: invalid Bot API method name {method!r}")
        payload = payload or {}
        if self.dry_run:
            return self._dry_result(method, payload)
        if not self.token:
            raise PlatformConfigError(f"{self.label}: bot token is missing")
        if not self.base_url.startswith(("http://", "https://")):
            raise PlatformConfigError(f"{self.label}: base_url is invalid: {self.base_url!r}")
        url = self._url(method)
        if not retry:
            return self._parse_response(method, self._post_once(url, payload, files_spec))
        return retry_call(
            lambda: self._parse_response(method, self._post_once(url, payload, files_spec)),
            attempts=attempts or self.max_attempts,
            base_delay=self.base_delay,
            max_delay=self.max_delay,
            label=f"{self.label}:{method}",
        )

    # -- convenience methods used by the admin bot ------------------------
    def get_updates(
        self,
        offset: int = 0,
        *,
        limit: int = 50,
        timeout: int = 0,
        allowed_updates: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "offset": max(0, int(offset)),
            "limit": max(1, min(100, int(limit))),
            "timeout": max(0, min(50, int(timeout))),
        }
        if allowed_updates:
            payload["allowed_updates"] = allowed_updates
        result = self.call("getUpdates", payload, retry=False)
        if isinstance(result, list):
            return [item for item in result if isinstance(item, dict)]
        if isinstance(result, dict) and isinstance(result.get("messages"), list):
            return [item for item in result["messages"] if isinstance(item, dict)]
        return []

    def delete_webhook(self) -> bool:
        result = self.call("deleteWebhook", {"drop_pending_updates": False}, retry=False)
        return bool(result) if not self.dry_run else True


# ---------------------------------------------------------------------------
# Publisher
# ---------------------------------------------------------------------------
class BotApiPublisher(Publisher):
    """Telegram-like channel publisher (sendMessage/sendPhoto/album/poll)."""

    name = "botapi"
    DEFAULT_BASE_URL = ""
    DEFAULT_TOKEN_ENV = ""
    DEFAULT_CHANNEL_ENV = ""
    CLIENT_CLS = BotApiClient
    DEFAULT_FEATURES: dict[str, Any] = {
        "polls": False,
        "photos": True,
        "album": True,
        "blockquote": False,
        "pre": True,
        "caption_limit": 1024,
        "poll_reply": False,
    }
    DEFAULT_GEO_BLOCK: dict[str, Any] = {
        "enabled": False,
        "status_codes": [403, 451],
        "keywords": [],
        "connection_errors_are_geo": False,
        "non_json_forbidden_is_geo": False,
    }

    def __init__(self, cfg: Config, dry_run: bool = False) -> None:
        super().__init__(cfg, dry_run=dry_run)
        self.pcfg = cfg.platform_cfg(self.name)
        self.token_env = str(self.pcfg.get("token_env") or self.DEFAULT_TOKEN_ENV)
        self.token = cfg.secret(self.token_env)
        self.channel_id = str(self.pcfg.get("channel_id") or "").strip() or cfg.secret(self.DEFAULT_CHANNEL_ENV)
        self.base_url = str(self.pcfg.get("base_url") or self.DEFAULT_BASE_URL).strip()
        self.features = deep_merge(self.DEFAULT_FEATURES, self.pcfg.get("features") or {})
        try:
            self.max_message_chars = max(256, min(4096, int(self.pcfg.get("max_message_chars") or 3800)))
        except (TypeError, ValueError):
            self.max_message_chars = 3800
        try:
            self.caption_limit = max(64, min(1024, int(self.features.get("caption_limit") or 1024)))
        except (TypeError, ValueError):
            self.caption_limit = 1024
        self.parse_mode = str(self.pcfg.get("parse_mode") or "HTML").strip()
        self.silent = bool(self.pcfg.get("silent", False))
        self.protect = bool(self.pcfg.get("protect_content", False))
        self.disable_preview = not bool(self.pcfg.get("link_preview", cfg.get_bool("channel.link_preview", False)))
        self.photo_fallback = bool(self.pcfg.get("photo_fallback", True))
        self.signature = str(cfg.get("channel.signature") or "")
        self.geo_block = deep_merge(self.DEFAULT_GEO_BLOCK, self.pcfg.get("geo_block") or {})
        try:
            max_attempts = max(1, int(self.pcfg.get("retry_attempts") or 2))
        except (TypeError, ValueError):
            max_attempts = 2
        self.client = self.CLIENT_CLS(
            self.base_url,
            self.token,
            label=self.name,
            dry_run=dry_run,
            geo_block=self.geo_block,
            timeout=float(self.pcfg.get("timeout_seconds") or 30),
            max_attempts=max_attempts,
        )

    # -- validation -------------------------------------------------------
    def validate(self) -> list[str]:
        problems: list[str] = []
        if not self.token:
            problems.append(f"{self.token_env} is not set (bot token)")
        if not self.channel_id:
            problems.append("channel_id is empty")
        if not self.base_url.startswith(("http://", "https://")):
            problems.append(f"base_url is invalid: {self.base_url!r}")
        if self.parse_mode.upper() != "HTML":
            problems.append(f"parse_mode must be 'HTML' (got {self.parse_mode!r})")
        raw_max = self.pcfg.get("max_message_chars")
        try:
            raw_max_int = int(raw_max if raw_max is not None else 3800)
            if not 256 <= raw_max_int <= 4096:
                problems.append("max_message_chars must be between 256 and 4096")
        except (TypeError, ValueError):
            problems.append("max_message_chars must be an integer")
        raw_caption = self.features.get("caption_limit")
        try:
            raw_caption_int = int(raw_caption if raw_caption is not None else 1024)
            if not 64 <= raw_caption_int <= 1024:
                problems.append("features.caption_limit must be between 64 and 1024")
        except (TypeError, ValueError):
            problems.append("features.caption_limit must be an integer")
        return problems

    # -- planning ---------------------------------------------------------
    def _clean_media(self, media: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
        cleaned: list[dict[str, Any]] = []
        warnings: list[str] = []
        for item in media or []:
            if not isinstance(item, dict):
                continue
            entry: dict[str, Any] = {}
            raw_path = str(item.get("path") or "").strip()
            if raw_path:
                path = Path(raw_path)
                if not path.is_absolute():
                    path = self.cfg.root / path
                if path.exists():
                    entry["path"] = str(path)
                else:
                    warnings.append(f"media file missing, skipped: {raw_path}")
                    continue
            url = str(item.get("url") or "").strip()
            file_id = str(item.get("file_id") or "").strip()
            if not entry.get("path") and url.startswith(("http://", "https://")):
                entry["url"] = url
            if not entry.get("path") and not entry.get("url") and file_id:
                entry["file_id"] = file_id
            if entry:
                cleaned.append(entry)
            elif not raw_path:
                warnings.append("media item has no path/url/file_id, skipped")
        return cleaned, warnings

    def _native_poll(self, blocks: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, list[str]]:
        if not self.features.get("polls"):
            return None, []
        block = next((item for item in blocks if str(item.get("kind") or "") == "poll"), None)
        if block is None:
            return None, []
        warnings: list[str] = []
        question = " ".join(str(block.get("question") or "").split())[:300]
        options = [" ".join(str(option).split())[:100] for option in (block.get("options") or []) if str(option).strip()]
        options = [option for option in options if option][:10]
        if not question or len(options) < 2:
            warnings.append("poll has no question or fewer than 2 options; rendered as text")
            return None, warnings
        poll_type = "quiz" if str(block.get("type") or "regular").strip().lower() == "quiz" else "regular"
        correct: int | None = None
        if poll_type == "quiz":
            try:
                correct = int(block.get("correct_option_id"))
            except (TypeError, ValueError):
                correct = None
            if correct is None or not 0 <= correct < len(options):
                warnings.append("quiz poll has no valid correct_option_id; sent as regular poll")
                poll_type, correct = "regular", None
        explanation = str(block.get("explanation") or "").strip()[:200] if poll_type == "quiz" else ""
        return {
            "question": question,
            "options": options,
            "type": poll_type,
            "correct_option_id": correct,
            "explanation": explanation,
        }, warnings

    def plan(self, post: Post, variant: Variant) -> Formatted:
        """Build the exact send plan (no network)."""
        warnings: list[str] = []
        blocks = effective_blocks(post, variant)
        media, media_warnings = self._clean_media(effective_media(post, variant))
        warnings.extend(media_warnings)
        photos_on = bool(self.features.get("photos", True))
        if effective_media(post, variant) and not photos_on:
            warnings.append("media skipped: photos are disabled for this platform")
        if media and not photos_on:
            media = []
        poll, poll_warnings = self._native_poll(blocks)
        warnings.extend(poll_warnings)
        use_native_poll = poll is not None
        html_full = render_html(
            post, variant,
            signature=self.signature,
            blockquote=bool(self.features.get("blockquote")),
            pre=bool(self.features.get("pre", True)),
            include_polls=not use_native_poll,
        )
        plain_full = render_plain(post, variant, signature=self.signature, include_polls=not use_native_poll)
        if not html_full.strip() and not use_native_poll:
            warnings.append("post is empty")
            return Formatted(platform=self.name, plain="", parts=[], warnings=warnings)

        parts: list[dict[str, Any]] = []
        if media:
            if visible_len(html_full) <= self.caption_limit:
                caption_html = html_full
            else:
                # Caption too long: short title caption on the photo, full text as follow-up.
                title = effective_title(post, variant) or "Lumina"
                caption_html = truncate_html_visible(f"<b>{escape_html(title)}</b>", self.caption_limit)
            use_album = len(media) > 1 and bool(self.features.get("album", True))
            if use_album:
                if len(media) > 10:
                    warnings.append("album trimmed to 10 photos")
                parts.append({"kind": "album", "media": media[:10], "caption": caption_html})
            else:
                if len(media) > 1:
                    warnings.append("only the first media item is used (album disabled)")
                parts.append({"kind": "photo", "media": media[0], "caption": caption_html})
            if visible_len(caption_html) < visible_len(html_full):
                parts.append({"kind": "text", "html": html_full, "reply_to_previous": True})
        elif html_full.strip():
            chunks = split_html(html_full, self.max_message_chars)
            if len(chunks) > 1:
                warnings.append(f"text split into {len(chunks)} messages ({self.max_message_chars}-char limit)")
            for chunk in chunks:
                parts.append({"kind": "text", "html": chunk, "reply_to_previous": False})
        if use_native_poll:
            parts.append({"kind": "poll", "poll": poll})
        return Formatted(platform=self.name, plain=plain_full, parts=parts, warnings=warnings)

    def format(self, post: Post, variant: Variant) -> Formatted:
        return self.plan(post, variant)

    # -- low level send helpers ------------------------------------------
    def _base_payload(self) -> dict[str, Any]:
        return {
            "chat_id": self.channel_id,
            "disable_notification": self.silent,
            "protect_content": self.protect,
        }

    @staticmethod
    def _message_id(result: Any) -> int | None:
        if isinstance(result, dict):
            try:
                value = int(result.get("message_id") or 0)
            except (TypeError, ValueError):
                return None
            return value or None
        return None

    @staticmethod
    def _html_error(exc: Exception) -> bool:
        text = str(exc).lower()
        return any(token in text for token in ("entit", "parse", "tag", "html", "unsupported start tag"))

    def _send_text(self, html_text: str, *, reply_to: int | None = None) -> int | None:
        payload = self._base_payload()
        payload.update({
            "text": html_text,
            "parse_mode": self.parse_mode,
            "disable_web_page_preview": self.disable_preview,
        })
        if reply_to:
            payload["reply_to_message_id"] = int(reply_to)
            payload["allow_sending_without_reply"] = True
        try:
            result = self.client.call("sendMessage", payload, retry=True)
        except FormatError as exc:
            if self.parse_mode.upper() == "HTML" and self._html_error(exc):
                log.warning("%s rejected HTML (%s); retrying this chunk as plain text", self.name, exc)
                payload.pop("parse_mode", None)
                payload["text"] = strip_html(html_text)
                result = self.client.call("sendMessage", payload, retry=True)
            else:
                raise
        return self._message_id(result)

    def _send_plain(self, text: str, *, reply_to: int | None = None, use_html: bool = False) -> int | None:
        payload = self._base_payload()
        payload.update({"text": text, "disable_web_page_preview": self.disable_preview})
        if use_html:
            payload["parse_mode"] = self.parse_mode
        if reply_to:
            payload["reply_to_message_id"] = int(reply_to)
            payload["allow_sending_without_reply"] = True
        result = self.client.call("sendMessage", payload, retry=True)
        return self._message_id(result)

    def _split_plain(self, text: str, limit: int) -> list[str]:
        chunks: list[str] = []
        current = ""
        for paragraph in str(text or "").split("\n\n"):
            candidate = paragraph if not current else current + "\n\n" + paragraph
            if len(candidate) <= limit:
                current = candidate
                continue
            if current:
                chunks.append(current)
                current = ""
            while len(paragraph) > limit:
                cut = paragraph.rfind(" ", 0, limit)
                if cut <= limit // 2:
                    cut = limit
                chunks.append(paragraph[:cut].rstrip())
                paragraph = paragraph[cut:].lstrip()
            current = paragraph
        if current:
            chunks.append(current)
        return chunks

    def _send_plain_chunks(self, text: str, *, reply_to: int | None = None) -> list[int]:
        ids: list[int] = []
        last_id = reply_to
        for chunk in self._split_plain(text, self.max_message_chars):
            message_id = self._send_plain(chunk, reply_to=last_id)
            if message_id:
                ids.append(message_id)
                last_id = message_id
        return ids

    def _photo_payload(self, caption: str) -> dict[str, Any]:
        payload = self._base_payload()
        payload.update({"caption": caption, "parse_mode": self.parse_mode})
        return payload

    def _send_photo(self, media: dict[str, Any], caption: str) -> int | None:
        payload = self._photo_payload(caption)
        files_spec: dict[str, tuple[str, str]] | None = None
        if media.get("path"):
            files_spec = {"photo": (str(media["path"]), MIME_BY_SUFFIX.get(Path(str(media["path"])).suffix.lower(), "application/octet-stream"))}
        elif media.get("url"):
            payload["photo"] = media["url"]
        elif media.get("file_id"):
            payload["photo"] = media["file_id"]
        else:
            raise FormatError(f"{self.name}: media item has no path/url/file_id")
        try:
            result = self.client.call("sendPhoto", payload, files_spec=files_spec, retry=True)
        except FormatError as exc:
            if self.parse_mode.upper() == "HTML" and self._html_error(exc) and caption:
                payload.pop("parse_mode", None)
                payload["caption"] = strip_html(caption)
                result = self.client.call("sendPhoto", payload, files_spec=files_spec, retry=True)
            else:
                raise
        return self._message_id(result)

    def _album_payload(self, media: list[dict[str, Any]], caption: str, plain_caption: bool) -> tuple[dict[str, Any], dict[str, tuple[str, str]] | None]:
        payload = self._base_payload()
        entries: list[dict[str, Any]] = []
        files_spec: dict[str, tuple[str, str]] = {}
        for index, item in enumerate(media[:10]):
            entry: dict[str, Any] = {"type": "photo"}
            if item.get("path"):
                field = f"photo{index}"
                path = str(item["path"])
                files_spec[field] = (path, MIME_BY_SUFFIX.get(Path(path).suffix.lower(), "application/octet-stream"))
                entry["media"] = f"attach://{field}"
            elif item.get("url"):
                entry["media"] = item["url"]
            elif item.get("file_id"):
                entry["media"] = item["file_id"]
            else:
                continue
            if not entries:
                entry["caption"] = strip_html(caption) if plain_caption else caption
                if not plain_caption:
                    entry["parse_mode"] = self.parse_mode
            entries.append(entry)
        if len(entries) < 2:
            raise FormatError(f"{self.name}: album needs at least 2 valid photos")
        payload["media"] = json.dumps(entries, ensure_ascii=False)
        return payload, (files_spec or None)

    def _send_album(self, media: list[dict[str, Any]], caption: str) -> int | None:
        payload, files_spec = self._album_payload(media, caption, plain_caption=False)
        try:
            result = self.client.call("sendMediaGroup", payload, files_spec=files_spec, retry=True)
        except FormatError as exc:
            if self.parse_mode.upper() == "HTML" and self._html_error(exc):
                payload, files_spec = self._album_payload(media, caption, plain_caption=True)
                result = self.client.call("sendMediaGroup", payload, files_spec=files_spec, retry=True)
            else:
                raise
        if isinstance(result, list):
            for item in result:
                message_id = self._message_id(item)
                if message_id:
                    return message_id
        return self._message_id(result)

    def _send_poll(self, poll: dict[str, Any]) -> int | None:
        payload = self._base_payload()
        payload.update({
            "question": poll["question"],
            "options": json.dumps([{"text": option} for option in poll["options"]], ensure_ascii=False),
            "is_anonymous": True,
            "type": poll.get("type") or "regular",
        })
        if payload["type"] == "quiz":
            payload["correct_option_id"] = int(poll.get("correct_option_id") or 0)
            explanation = str(poll.get("explanation") or "").strip()
            if explanation:
                payload["explanation"] = escape_html(explanation[:200])
                payload["explanation_parse_mode"] = "HTML"
        result = self.client.call("sendPoll", payload, retry=True)
        return self._message_id(result)

    # -- send -------------------------------------------------------------
    def send(self, post: Post, variant: Variant) -> SendResult:
        if self.dry_run:
            plan = self.plan(post, variant)
            return SendResult(
                ok=True,
                external_id="dry-run",
                message="dry-run",
                meta={"parts": [part["kind"] for part in plan.parts], "warnings": list(plan.warnings)},
            )
        problems = self.validate()
        if problems:
            raise PlatformConfigError(f"{self.name}: " + "; ".join(problems))
        plan = self.plan(post, variant)
        if not plan.parts:
            raise FormatError(f"{self.name}: post is empty")
        meta: dict[str, Any] = {"parts": [], "warnings": list(plan.warnings)}
        message_ids: list[int] = []
        last_id: int | None = None
        photo_fallback_done = False

        for part in plan.parts:
            kind = part["kind"]
            # A photo/album that was rejected and replaced by the plain-text
            # fallback already delivered the full text; skip its follow-up.
            if photo_fallback_done and kind == "text" and part.get("reply_to_previous"):
                continue
            try:
                if kind == "text":
                    message_id = self._send_text(part["html"], reply_to=last_id if part.get("reply_to_previous") else None)
                elif kind == "photo":
                    message_id = self._send_photo(part["media"], part["caption"])
                elif kind == "album":
                    message_id = self._send_album(part["media"], part["caption"])
                elif kind == "poll":
                    message_id = self._send_poll(part["poll"])
                else:
                    continue
            except FormatError as exc:
                if kind in ("photo", "album") and self.photo_fallback:
                    log.warning("%s rejected the media (%s); falling back to text only", self.name, exc)
                    meta["photo_fallback"] = True
                    meta["photo_error"] = str(exc)[:300]
                    meta["warnings"].append("photo rejected by platform; text sent instead")
                    photo_fallback_done = True
                    fallback_id = self._send_plain_chunks(plan.plain, reply_to=None)
                    message_ids.extend(fallback_id)
                    if fallback_id:
                        last_id = fallback_id[-1]
                        meta["parts"].append("text_fallback")
                    continue
                raise
            if message_id:
                message_ids.append(message_id)
                last_id = message_id
            meta["parts"].append(kind)

        external_id = str(message_ids[0]) if message_ids else "sent"
        if message_ids:
            meta["message_ids"] = message_ids
        return SendResult(ok=True, external_id=external_id, message="ok", meta=meta)

    # -- health -----------------------------------------------------------
    def healthcheck(self) -> dict[str, Any]:
        started = time.monotonic()
        if self.dry_run:
            return {"ok": True, "error_kind": "", "message": "dry-run", "latency_ms": 0, "details": {"dry_run": True}}
        problems = self.validate()
        if problems:
            return {"ok": False, "error_kind": "config", "message": "; ".join(problems), "latency_ms": 0, "details": {}}
        try:
            me = self.client.call("getMe", {}, retry=True)
            chat = self.client.call("getChat", {"chat_id": self.channel_id}, retry=True)
        except PlatformError as exc:
            return {
                "ok": False,
                "error_kind": exc.kind,
                "message": str(exc)[:300],
                "latency_ms": int((time.monotonic() - started) * 1000),
                "details": {},
            }
        latency = int((time.monotonic() - started) * 1000)
        me = me if isinstance(me, dict) else {}
        chat = chat if isinstance(chat, dict) else {}
        details: dict[str, Any] = {
            "bot": str(me.get("username") or ""),
            "chat_title": str(chat.get("title") or ""),
            "chat_type": str(chat.get("type") or ""),
            "chat_id": chat.get("id"),
        }
        bot_id = me.get("id")
        if isinstance(bot_id, int) and bot_id > 0:
            try:
                member = self.client.call("getChatMember", {"chat_id": self.channel_id, "user_id": bot_id}, retry=False)
                status = str(member.get("status") or "") if isinstance(member, dict) else ""
                details["bot_status"] = status
                if status and status not in ("administrator", "creator"):
                    return {
                        "ok": False,
                        "error_kind": "auth",
                        "message": f"{self.name}: bot status is '{status}', but it must be an administrator of the channel",
                        "latency_ms": latency,
                        "details": details,
                    }
            except PlatformError as exc:
                # Some Bot API clones do not implement getChatMember; treat as unknown.
                details["bot_status"] = "unknown"
                details["member_check_error"] = str(exc)[:200]
        return {"ok": True, "error_kind": "", "message": "ok", "latency_ms": latency, "details": details}
