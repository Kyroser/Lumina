"""Shared helpers for the Lumina unit tests (stdlib unittest only)."""

from __future__ import annotations

import copy
import os
import shutil
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from bot.config import Config
from bot.models import Post, Variant
from bot.platforms.base import Formatted, Publisher, SendResult

PROJECT_ROOT = Path(__file__).resolve().parents[1]

NOW = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)


def merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


@contextmanager
def env(**values: Any) -> Iterator[None]:
    """Replace the process environment completely for one test block."""
    mapping = {key: str(value) for key, value in values.items() if value is not None}
    with mock.patch.dict(os.environ, mapping, clear=True):
        yield


class TempProject:
    """A throw-away project root with copied data files and a Config."""

    def __init__(self, tmpdir: Any, *, extra: dict[str, Any] | None = None, platforms: dict[str, Any] | None = None) -> None:
        self.root = Path(tmpdir)
        for rel in ("data/commands/archive", "data/assisted", "data/reports", "media/fonts", "docs"):
            (self.root / rel).mkdir(parents=True, exist_ok=True)
        for name in ("tools.json", "angles.json", "brand.yaml", "cta.yaml", "banned_phrases.json", "persona.md"):
            shutil.copyfile(PROJECT_ROOT / "data" / name, self.root / "data" / name)
        self.data: dict[str, Any] = {
            "paths": {"dashboard_src": str(PROJECT_ROOT / "dashboard")},
            "platforms": platforms if platforms is not None else {
                "telegram": {"enabled": True, "channel_id": "@lumina_test"},
                "bale": {"enabled": False, "channel_id": "@bale_test"},
            },
            "content": {"approval": {"mode": "off", "started_at": ""}},
            "admin": {"chat_id": "999", "transport": "telegram"},
        }
        if extra:
            self.data = merge(self.data, extra)
        self.cfg = Config(self.data, root=self.root)

    def reconfigure(self, *, extra: dict[str, Any] | None = None, platforms: dict[str, Any] | None = None) -> Config:
        data = copy.deepcopy(self.data)
        if platforms is not None:
            data["platforms"] = platforms
        if extra:
            data = merge(data, extra)
        self.data = data
        self.cfg = Config(data, root=self.root)
        return self.cfg


def both_platforms() -> dict[str, Any]:
    return {
        "telegram": {"enabled": True, "channel_id": "@lumina_test"},
        "bale": {"enabled": True, "channel_id": "@bale_test"},
    }


def make_post(
    pid: str = "p_20261217_aaaaaa",
    *,
    status: str = "queued",
    platforms: tuple[str, ...] = ("telegram",),
    scheduled_at: str | None = None,
    now: datetime = NOW,
    body: str = "متن تست پست لومینا",
    title: str = "عنوان تست",
    quality: float = 8.5,
    **variant_kwargs: Any,
) -> Post:
    if scheduled_at is None:
        scheduled_at = (now - timedelta(minutes=1)).isoformat()
    post = Post(
        id=pid,
        language="fa",
        type="tutorial",
        angle="workflow_in_15_minutes",
        entities=["ChatGPT"],
        title=title,
        body_blocks=[{"kind": "paragraph", "text": body}],
        hashtags=["#تست"],
        source={"url": "https://example.com/src", "publisher": "Example", "title": "Example"},
        quality={"score": quality},
    )
    for platform in platforms:
        post.variants[platform] = Variant(
            platform=platform,
            status=status,
            scheduled_at=scheduled_at,
            **variant_kwargs,
        )
    return post


class FakeClient:
    """Stand-in for BotApiClient that records every call."""

    def __init__(
        self,
        responses: dict[str, Any] | None = None,
        updates: list[dict[str, Any]] | None = None,
        bot_username: str = "",
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any], Any]] = []
        self.responses = dict(responses or {})
        self.updates = updates if isinstance(updates, BaseException) else list(updates or [])
        self.bot_username = bot_username
        self.deleted_webhook = False

    def _resolve(self, method: str, payload: dict[str, Any]) -> Any:
        value = self.responses.get(method, {"ok": True, "result": {"message_id": 1}})
        if isinstance(value, BaseException):
            raise value
        if callable(value):
            value = value(payload)
            if isinstance(value, BaseException):
                raise value
        if isinstance(value, list):
            value = value.pop(0) if value else {"ok": True, "result": {"message_id": 1}}
            if isinstance(value, BaseException):
                raise value
        return copy.deepcopy(value) if not callable(value) else value

    def call(self, method: str, payload: dict[str, Any] | None = None, *, files_spec: Any = None, retry: bool = True, attempts: int | None = None) -> Any:
        self.calls.append((method, copy.deepcopy(dict(payload or {})), files_spec))
        return self._resolve(method, dict(payload or {}))

    def get_updates(self, offset: int = 0, *, limit: int = 50, timeout: int = 0, allowed_updates: Any = None) -> list[dict[str, Any]]:
        self.calls.append(("getUpdates", {"offset": offset, "limit": limit, "timeout": timeout}, None))
        if isinstance(self.updates, BaseException):
            raise self.updates
        return [copy.deepcopy(item) for item in self.updates if int(item.get("update_id", 0)) >= offset]

    def delete_webhook(self) -> bool:
        self.calls.append(("deleteWebhook", {}, None))
        self.deleted_webhook = True
        return True

    def methods(self) -> list[str]:
        return [call[0] for call in self.calls]

    def payloads(self, method: str) -> list[dict[str, Any]]:
        return [call[1] for call in self.calls if call[0] == method]


class FakePublisher(Publisher):
    """Publisher test double: scripted send results, records sends."""

    def __init__(self, name: str, send_results: list[Any] | None = None, health: dict[str, Any] | None = None) -> None:
        self.name = name
        self.cfg = None
        self.dry_run = False
        self.send_results = list(send_results or [])
        self.sent: list[tuple[str, str]] = []
        self.health_result = health or {"ok": True, "error_kind": "", "message": "ok", "latency_ms": 1, "details": {}}
        self.health_calls = 0

    def validate(self) -> list[str]:
        return []

    def format(self, post: Post, variant: Variant) -> Formatted:
        return Formatted(platform=self.name, plain="plain", parts=[{"kind": "text"}])

    def send(self, post: Post, variant: Variant) -> SendResult:
        self.sent.append((post.id, variant.platform))
        if self.send_results:
            outcome = self.send_results.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            if callable(outcome):
                outcome = outcome(post, variant)
                if isinstance(outcome, BaseException):
                    raise outcome
            if outcome is not None:
                return outcome
        return SendResult(ok=True, external_id="ext_1", message="ok", meta={"parts": ["text"], "warnings": []})

    def healthcheck(self) -> dict[str, Any]:
        self.health_calls += 1
        if isinstance(self.health_result, BaseException):
            raise self.health_result
        return dict(self.health_result)


def admin_update(update_id: int, text: str, chat_id: Any = "999", user_id: int = 777) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id * 10,
            "from": {"id": user_id, "is_bot": False, "first_name": "Admin"},
            "chat": {"id": chat_id, "type": "private"},
            "date": 1765000000,
            "text": text,
        },
    }
