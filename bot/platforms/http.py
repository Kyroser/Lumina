"""Small JSON HTTP client for non-Telegram platform APIs (X, Instagram Graph).

Retry/backoff, network classification and HTTP error classification live here
so the Part 3 adapters stay small. Every endpoint, token env name and payload
rule is supplied by the adapter/config — this module makes no assumptions about
any third-party API shape beyond "JSON in, JSON out".

Dry-run never touches the network. Errors never include tokens or URLs with
credentials.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import requests

from bot.errors import (
    AuthError,
    FormatError,
    GeoBlockedError,
    PlatformConfigError,
    RateLimitedError,
    TransientError,
)
from bot.utils import retry_call

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Error classification (pure function -> easy to unit test)
# ---------------------------------------------------------------------------
def _error_message(parsed: Any, body: str) -> str:
    """Extract a short human-readable message from common JSON error shapes.

    Understands Meta Graph ({"error": {"message": ...}}), X API v2
    ({"title": ..., "detail": ..., "errors": [...]}) and plain
    {"message"/"detail"/"description": ...} bodies.
    """
    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, dict):
            parts = []
            for key in ("message", "type", "code", "error_subcode"):
                value = error.get(key)
                if value is not None and str(value).strip():
                    parts.append(str(value).strip())
            if parts:
                return " ".join(parts)[:400]
            return json.dumps(error, ensure_ascii=False)[:400]
        if isinstance(error, str) and error.strip():
            return error.strip()[:400]
        for key in ("detail", "message", "title", "description", "reason"):
            value = parsed.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:400]
        errors = parsed.get("errors")
        if isinstance(errors, list) and errors:
            messages: list[str] = []
            for item in errors[:3]:
                if isinstance(item, dict):
                    messages.append(str(item.get("message") or item.get("detail") or item))
                else:
                    messages.append(str(item))
            return "; ".join(messages)[:400]
        if isinstance(errors, str) and errors.strip():
            return errors.strip()[:400]
    return " ".join(str(body or "").split())[:300]


def classify_api_error(
    status_code: int,
    body_text: str,
    geo_block: dict[str, Any] | None,
    label: str,
    method: str = "",
) -> Any:
    """Turn a non-2xx JSON API response into a classified PlatformError."""
    geo = geo_block or {}
    enabled = bool(geo.get("enabled"))
    try:
        status_codes = {int(code) for code in (geo.get("status_codes") or [403, 451])}
    except (TypeError, ValueError):
        status_codes = {403, 451}
    keywords = [str(keyword).lower() for keyword in (geo.get("keywords") or [])]
    body = str(body_text or "")
    lowered = body[:4000].lower()
    try:
        parsed = json.loads(body) if body.strip() else None
    except (ValueError, TypeError):
        parsed = None
    message = _error_message(parsed, body)
    where = f"{label} {method}".strip()

    if status_code == 429:
        retry_after: float | None = None
        if isinstance(parsed, dict):
            error_obj = parsed.get("error") if isinstance(parsed.get("error"), dict) else {}
            params_obj = parsed.get("parameters") if isinstance(parsed.get("parameters"), dict) else {}
            for raw in (
                parsed.get("retry_after"),
                params_obj.get("retry_after"),
                error_obj.get("retry_after") if isinstance(error_obj, dict) else None,
            ):
                if raw is None:
                    continue
                try:
                    retry_after = max(0.0, float(raw))
                except (TypeError, ValueError):
                    continue
                break
        return RateLimitedError(f"{where}: rate limited ({message[:220]})", retry_after=retry_after)
    if status_code >= 500:
        return TransientError(f"{where}: server error {status_code}: {message[:200]}")
    combined = (lowered + " " + message.lower())[:4000]
    if enabled and status_code in status_codes and keywords and any(keyword in combined for keyword in keywords):
        return GeoBlockedError(f"{where}: looks geo-blocked ({status_code}: {message[:200]})")
    if status_code == 401:
        return AuthError(f"{where}: unauthorized — check the access token ({message[:180]})")
    if status_code == 403:
        return AuthError(f"{where}: forbidden — check token scopes/permissions ({message[:180]})")
    if status_code == 404:
        return PlatformConfigError(f"{where}: not found — check base_url/account id ({message[:180]})")
    if 400 <= status_code < 500:
        return FormatError(f"{where}: rejected ({status_code}): {message[:300]}")
    return FormatError(f"{where}: unexpected HTTP {status_code}: {message[:200]}")


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------
class JsonHttpClient:
    """Minimal JSON-over-HTTP client with retry and error classification."""

    def __init__(
        self,
        label: str = "api",
        *,
        dry_run: bool = False,
        geo_block: dict[str, Any] | None = None,
        timeout: float = 30.0,
        max_attempts: int = 2,
        base_delay: float = 1.0,
        max_delay: float = 20.0,
        session: Any = None,
        default_headers: dict[str, str] | None = None,
    ) -> None:
        self.label = str(label or "api")
        self.dry_run = bool(dry_run)
        self.geo_block = dict(geo_block or {})
        self.timeout = float(timeout)
        self.max_attempts = max(1, int(max_attempts))
        self.base_delay = float(base_delay)
        self.max_delay = float(max_delay)
        self.session = session if session is not None else requests
        self.default_headers = dict(default_headers or {})

    @staticmethod
    def _connection_like(exc: BaseException) -> bool:
        return isinstance(
            exc,
            (requests.exceptions.ConnectionError, requests.exceptions.SSLError, requests.exceptions.ConnectTimeout),
        )

    def _perform(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        op: str = "",
    ) -> Any:
        merged_headers = {"Accept": "application/json"}
        merged_headers.update(self.default_headers)
        if headers:
            merged_headers.update(headers)
        where = f"{self.label} {op or method}".strip()
        try:
            response = self.session.request(
                method,
                url,
                params=params,
                data=data,
                json=json_body,
                headers=merged_headers,
                timeout=self.timeout,
            )
        except requests.exceptions.RequestException as exc:
            if (
                self._connection_like(exc)
                and self.geo_block.get("enabled")
                and self.geo_block.get("connection_errors_are_geo")
            ):
                raise GeoBlockedError(
                    f"{where}: connection failed ({type(exc).__name__}) — runner IP may be geo-blocked: {exc}"
                ) from exc
            raise TransientError(f"{where}: network error ({type(exc).__name__}): {exc}") from exc

        status = int(getattr(response, "status_code", 0) or 0)
        text = str(getattr(response, "text", "") or "")
        try:
            data_parsed = response.json()
        except (ValueError, TypeError):
            data_parsed = None
        if 200 <= status < 300:
            if status == 204:
                return {}
            if isinstance(data_parsed, (dict, list)):
                return data_parsed
            raise FormatError(f"{where}: HTTP {status} with a non-JSON body")
        raise classify_api_error(status, text, self.geo_block, self.label, method=op or method)

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        retry: bool = True,
        attempts: int | None = None,
        op: str = "",
    ) -> Any:
        if self.dry_run:
            return {"dry_run": True}
        method_upper = str(method or "GET").upper()
        call = lambda: self._perform(  # noqa: E731
            method_upper,
            url,
            params=params,
            data=data,
            json_body=json_body,
            headers=headers,
            op=op,
        )
        if not retry:
            return call()
        return retry_call(
            call,
            attempts=self.max_attempts if attempts is None else max(1, int(attempts)),
            base_delay=self.base_delay,
            max_delay=self.max_delay,
            label=f"{self.label}:{op or method_upper}",
        )
