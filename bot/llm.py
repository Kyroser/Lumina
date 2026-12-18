"""Free-tier LLM access for the Part 2 writer.

Design goals:
  * no vendor SDK: plain HTTP through ``requests`` (already a dependency),
  * providers are tried in the order listed in config.yaml; a missing token,
    an exhausted daily cap, an HTTP error or malformed JSON falls through to
    the next provider,
  * every real request consumes the provider's per-day budget stored in
    state.json, so CI runs can never exceed the configured caps,
  * identical prompts return the cached answer for 30 days,
  * dry-run never makes a network call unless a test injects a session.

Third-party endpoints, model names and free-tier limits change frequently.
They are configuration, not guarantees — verify the official docs before
relying on them (see README "Honest notes").
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import requests

from bot.config import Config
from bot.errors import LLMError
from bot.state import StateStore
from bot.utils import ensure_aware, stable_hash, to_iso, truncate, utcnow

log = logging.getLogger(__name__)


@dataclass
class LLMResult:
    data: dict[str, Any]
    provider: str
    model: str
    cached: bool = False
    text: str = ""
    errors: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {"provider": self.provider, "model": self.model, "cached": self.cached}


# ---------------------------------------------------------------------------
# JSON extraction / repair
# ---------------------------------------------------------------------------
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")


_RETRY_AFTER_RE = re.compile(
    r"(?:try again in|retry[- ]after[:= ]+)\s*(?:"
    r"(?P<millis>\d+(?:\.\d+)?)\s*ms"
    r"|(?P<minutes>\d+)\s*m(?:in(?:ute)?s?)?(?:\s*(?P<secs>\d+(?:\.\d+)?)\s*s)?"
    r"|(?P<seconds>\d+(?:\.\d+)?)\s*s(?:ec(?:ond)?s?)?"
    r")",
    re.IGNORECASE,
)


def _retry_after_seconds(message: str) -> float | None:
    """Extract a retry delay from common 429 messages (Groq says '630ms' / '46.2s')."""
    text = str(message or "")
    match = _RETRY_AFTER_RE.search(text)
    if not match:
        return None
    try:
        if match.group("millis") is not None:
            return max(0.0, float(match.group("millis")) / 1000.0)
        if match.group("minutes") is not None:
            minutes = int(match.group("minutes"))
            seconds = float(match.group("secs") or 0)
            return max(0.0, minutes * 60.0 + seconds)
        return max(0.0, float(match.group("seconds")))
    except (TypeError, ValueError):
        return None


def extract_json_object(text: str) -> dict[str, Any]:
    """Parse the first JSON object in an LLM reply, tolerating fences/noise."""
    raw = str(text or "").strip()
    if not raw:
        raise LLMError("empty LLM response")
    raw = _FENCE_RE.sub("", raw).strip()
    candidates = [raw]
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        candidates.append(raw[start : end + 1])
    for candidate in candidates:
        for attempt in (candidate, _TRAILING_COMMA_RE.sub(r"\1", candidate)):
            try:
                parsed = json.loads(attempt)
            except (ValueError, TypeError):
                continue
            if isinstance(parsed, dict):
                return parsed
    raise LLMError(f"LLM did not return a valid JSON object: {truncate(raw, 160)}")


# ---------------------------------------------------------------------------
# Provider adapters (pure request/response translation)
# ---------------------------------------------------------------------------
def _provider_settings(raw: dict[str, Any]) -> dict[str, Any]:
    name = str(raw.get("name") or "").strip().lower()
    api_base = str(raw.get("api_base") or "").strip().rstrip("/")
    if not api_base:
        if name == "gemini":
            api_base = "https://generativelanguage.googleapis.com/v1beta"
        elif name == "groq":
            api_base = "https://api.groq.com/openai/v1"
        elif name == "openrouter":
            api_base = "https://openrouter.ai/api/v1"
    try:
        daily_limit = max(0, int(raw.get("daily_limit", 0) or 0))
    except (TypeError, ValueError):
        daily_limit = 0
    timeout_raw = raw.get("timeout_seconds")
    try:
        timeout_seconds = max(1.0, float(timeout_raw)) if timeout_raw not in (None, "") else 0.0
    except (TypeError, ValueError):
        timeout_seconds = 0.0
    return {
        "name": name,
        "enabled": bool(raw.get("enabled", True)),
        "token_env": str(raw.get("token_env") or "").strip(),
        "model": str(raw.get("model") or "").strip(),
        "api_base": api_base,
        "daily_limit": daily_limit,
        "timeout_seconds": timeout_seconds,
    }


def _gemini_payload(system: str, user: str, temperature: float, max_tokens: int) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {
            "temperature": float(temperature),
            "maxOutputTokens": int(max_tokens),
            "responseMimeType": "application/json",
        },
    }
    if system:
        payload["system_instruction"] = {"parts": [{"text": system}]}
    return payload


def _gemini_text(body: Any) -> str:
    if not isinstance(body, dict):
        raise LLMError("Gemini returned a non-object response")
    feedback = body.get("promptFeedback") if isinstance(body.get("promptFeedback"), dict) else {}
    if feedback.get("blockReason"):
        raise LLMError(f"Gemini blocked the prompt ({feedback.get('blockReason')})")
    candidates = body.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise LLMError("Gemini response has no candidates")
    content = candidates[0].get("content") if isinstance(candidates[0], dict) else None
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list):
        raise LLMError("Gemini response has no content parts")
    text = "".join(str(part.get("text") or "") for part in parts if isinstance(part, dict)).strip()
    if not text:
        raise LLMError("Gemini returned empty text")
    return text


def _openai_payload(model: str, system: str, user: str, temperature: float, max_tokens: int) -> dict[str, Any]:
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": user})
    return {
        "model": model,
        "messages": messages,
        "temperature": float(temperature),
        "max_tokens": int(max_tokens),
        "response_format": {"type": "json_object"},
    }


def _openai_text(body: Any) -> str:
    if not isinstance(body, dict):
        raise LLMError("provider returned a non-object response")
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LLMError("provider response has no choices")
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    text = str(message.get("content") or "").strip() if isinstance(message, dict) else ""
    if not text:
        raise LLMError("provider returned empty text")
    return text


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------
class LLMService:
    """Provider rotation + quota + cache + JSON validation."""

    def __init__(
        self,
        cfg: Config,
        state: StateStore,
        *,
        now: datetime | None = None,
        dry_run: bool = False,
        session: Any = None,
    ) -> None:
        self.cfg = cfg
        self.state = state
        self.now = ensure_aware(now or utcnow())
        self.day = cfg.local_day(self.now)
        self.dry_run = bool(dry_run)
        self.session = session
        self._explicit_session = session is not None
        self.temperature = cfg.get_float("llm.temperature", 0.7)
        self.max_tokens = cfg.get_int("llm.max_output_tokens", 2000)
        self.timeout = max(1.0, cfg.get_float("llm.timeout_seconds", 60))
        self.max_requests = max(0, cfg.get_int("llm.max_requests_per_run", 8))
        self.cache_enabled = cfg.get_bool("llm.cache_enabled", True)
        self.rate_limit_retries = max(0, cfg.get_int("llm.rate_limit_retries", 2))
        self.rate_limit_max_wait = max(0.0, cfg.get_float("llm.rate_limit_max_wait_seconds", 75))
        self.circuit_breaker_after = max(1, cfg.get_int("llm.circuit_breaker_after", 2))
        self.requests_this_run = 0
        self.providers = [
            _provider_settings(item)
            for item in cfg.get_list("llm.providers", [])
            if isinstance(item, dict) and _provider_settings(item)["name"]
        ]
        self._blocked_for_run: set[str] = set()
        self._quota_noted: set[str] = set()
        self._failure_counts: dict[str, int] = {}

    # -- introspection ----------------------------------------------------
    def provider_status(self) -> list[dict[str, Any]]:
        """Safe, token-free provider overview (used by validate/dashboard)."""
        rows: list[dict[str, Any]] = []
        for provider in self.providers:
            name = provider["name"]
            token = Config.secret(provider["token_env"])
            used = self.state.quota_used(name, self.day)
            limit = provider["daily_limit"]
            rows.append({
                "name": name,
                "model": provider["model"],
                "enabled": provider["enabled"],
                "token_env": provider["token_env"],
                "token_configured": bool(token),
                "daily_limit": limit,
                "used_today": used,
                "remaining_today": max(0, limit - used) if limit else None,
                "blocked_for_run": name in self._blocked_for_run,
            })
        return rows

    def _event(self, kind: str, message: str, provider: str = "") -> None:
        self.state.record_llm_event(kind, message, provider, self.now)

    def _request_text(self, provider: dict[str, Any], token: str, system: str, user: str) -> str:
        name = provider["name"]
        model = provider["model"]
        if not model:
            raise LLMError(f"provider {name} has no model configured")
        if not provider["api_base"]:
            raise LLMError(f"provider {name} has no api_base configured")
        requester = self.session if self.session is not None else requests
        if name == "gemini":
            url = f"{provider['api_base']}/models/{model}:generateContent"
            request_kwargs: dict[str, Any] = {"params": {"key": token}}
            payload = _gemini_payload(system, user, self.temperature, self.max_tokens)
        else:
            url = f"{provider['api_base']}/chat/completions"
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            if name == "openrouter":
                headers.setdefault("X-Title", "Lumina")
            request_kwargs = {"headers": headers}
            payload = _openai_payload(model, system, user, self.temperature, self.max_tokens)
            if name == "groq" and "gpt-oss" in model:
                # Reasoning models otherwise spend the output budget on hidden reasoning
                # and can fail Groq's strict JSON-mode validation.
                payload["reasoning_effort"] = "low"

        def _send(body_payload: dict[str, Any]) -> Any:
            timeout = float(provider.get("timeout_seconds") or 0) or self.timeout
            try:
                return requester.post(url, json=body_payload, timeout=timeout, **request_kwargs)
            except requests.RequestException as exc:
                raise LLMError(f"{name}: network error ({type(exc).__name__}: {truncate(str(exc), 160)})") from exc
            except Exception as exc:  # noqa: BLE001 - injected clients/tests, never crash pipeline
                if isinstance(exc, LLMError):
                    raise
                raise LLMError(f"{name}: request failed ({type(exc).__name__}: {truncate(str(exc), 160)})") from exc

        def _decode(resp: Any) -> tuple[int, Any]:
            status_code = int(getattr(resp, "status_code", 0) or 0)
            try:
                parsed_body = resp.json()
            except Exception:  # noqa: BLE001 - non-JSON error page
                parsed_body = None
            return status_code, parsed_body

        def _error_text(resp: Any, parsed_body: Any) -> str:
            text = ""
            if isinstance(parsed_body, dict):
                err = parsed_body.get("error")
                if isinstance(err, dict):
                    text = str(err.get("message") or err.get("status") or "")
                elif err:
                    text = str(err)
            if not text:
                text = truncate(str(getattr(resp, "text", "") or ""), 200)
            return text

        response = _send(payload)
        status, body = _decode(response)

        # Groq's JSON mode rejects the whole request with HTTP 400 when the model
        # produced invalid JSON. Retry once without response_format and let
        # extract_json_object() salvage or fall through to the next provider.
        if (
            status == 400
            and name != "gemini"
            and "response_format" in payload
            and "failed to generate json" in _error_text(response, body).lower()
        ):
            retry_payload = dict(payload)
            retry_payload.pop("response_format", None)
            response = _send(retry_payload)
            status, body = _decode(response)

        if status >= 400:
            error_text = _error_text(response, body)
            # Never include the query string / token in messages. Keep enough of the
            # error text for retry-after hints (Groq's 429 can exceed 220 chars).
            raise LLMError(f"{name}: HTTP {status}: {truncate(error_text, 400)}")
        if body is None:
            raise LLMError(f"{name}: response was not JSON")
        try:
            return _gemini_text(body) if name == "gemini" else _openai_text(body)
        except LLMError as exc:
            raise LLMError(f"{name}: {exc}") from exc

    def generate_json(self, system: str, user: str, *, cache_salt: str = "") -> LLMResult:
        """Return a validated JSON object from the first working provider."""
        cache_key = stable_hash("llm-v1", cache_salt, system[:2000], user)
        cache = self.state.data.setdefault("llm_cache", {})
        if self.cache_enabled and cache_key in cache:
            entry = cache.get(cache_key)
            if isinstance(entry, dict) and isinstance(entry.get("data"), dict):
                return LLMResult(
                    data=dict(entry["data"]),
                    provider=str(entry.get("provider") or "cache"),
                    model=str(entry.get("model") or ""),
                    cached=True,
                    text=str(entry.get("text") or ""),
                )

        if not self.providers:
            raise LLMError("no LLM providers configured (see llm.providers in config.yaml)")
        errors: list[str] = []
        saw_token = False
        for provider in self.providers:
            name = provider["name"]
            if not provider["enabled"]:
                continue
            if name in self._blocked_for_run:
                errors.append(f"{name}: blocked for this run after repeated failures or rate limits")
                continue
            token = Config.secret(provider["token_env"])
            if not token:
                errors.append(f"{name}: token {provider['token_env'] or '(unset)'} is missing")
                continue
            saw_token = True
            limit = provider["daily_limit"]
            if limit and self.state.quota_used(name, self.day) >= limit:
                if name not in self._quota_noted:
                    self._quota_noted.add(name)
                    self._event("quota_exhausted", f"daily_limit {limit} reached", name)
                errors.append(f"{name}: daily_limit {limit} reached")
                continue
            if self.max_requests and self.requests_this_run >= self.max_requests:
                errors.append(f"max_requests_per_run ({self.max_requests}) reached")
                break
            if self.dry_run and not self._explicit_session:
                raise LLMError("dry-run: live LLM requests are disabled (use dry-run offline drafts)")

            self.requests_this_run += 1
            text = ""
            failure: LLMError | None = None
            for retry_index in range(self.rate_limit_retries + 1):
                try:
                    text = self._request_text(provider, token, system, user)
                    failure = None
                    break
                except LLMError as exc:
                    failure = exc
                    error_str = str(exc)
                    if "HTTP 429" in error_str and retry_index < self.rate_limit_retries:
                        wait = _retry_after_seconds(error_str)
                        if wait is not None and wait <= self.rate_limit_max_wait:
                            log.warning(
                                "LLM provider %s rate limited; waiting %.1fs (retry %d/%d)",
                                name, wait + 0.5, retry_index + 1, self.rate_limit_retries,
                            )
                            time.sleep(wait + 0.5)
                            continue
                    break
            if failure is not None:
                # Count the attempted request against the daily cap anyway.
                self.state.quota_consume(name, self.day)
                self._event("request_failed", str(failure), name)
                errors.append(str(failure))
                log.warning("LLM provider %s failed: %s", name, failure)
                if "HTTP 429" in str(failure):
                    self._blocked_for_run.add(name)
                else:
                    fails = self._failure_counts.get(name, 0) + 1
                    self._failure_counts[name] = fails
                    if fails >= self.circuit_breaker_after:
                        self._blocked_for_run.add(name)
                        log.warning(
                            "LLM provider %s skipped for the rest of this run after %d failures",
                            name, fails,
                        )
                continue

            self._failure_counts[name] = 0
            self.state.quota_consume(name, self.day)
            try:
                data = extract_json_object(text)
            except LLMError as exc:
                self._event("invalid_json", str(exc), name)
                errors.append(f"{name}: {exc}")
                fails = self._failure_counts.get(name, 0) + 1
                self._failure_counts[name] = fails
                if fails >= self.circuit_breaker_after:
                    self._blocked_for_run.add(name)
                continue
            if self.cache_enabled:
                cache[cache_key] = {
                    "data": data,
                    "text": text[:4000],
                    "provider": name,
                    "model": provider["model"],
                    "created_at": to_iso(self.now),
                }
            self._event("ok", f"model={provider['model']}", name)
            return LLMResult(data=data, provider=name, model=provider["model"], cached=False, text=text, errors=errors)

        if not saw_token:
            if errors and all("is missing" in err for err in errors):
                raise LLMError("no LLM provider has a token configured (" + "; ".join(errors[:3]) + ")")
            if errors:
                raise LLMError("all LLM providers failed or hit their limits: " + "; ".join(errors[-3:]))
            if self.providers:
                raise LLMError("no enabled LLM provider is available for this run")
        raise LLMError("all LLM providers failed or hit their limits: " + "; ".join(errors[-3:] or ["no provider available"]))
