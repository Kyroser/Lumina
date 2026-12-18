"""The manually-verified tools knowledge base (data/tools.json).

Lumina's writer and QC pass may only claim something about a tool's price,
availability or Iran-access status when it is in this file and fresh (verified
within the last 60 days) or comes from the source text. Anything else must be
hedged and marked "needs verification" in the dashboard.

The dashboard / admin bot confirm a tool with /verify TOOL_ID [status].
"""

from __future__ import annotations

import copy
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from bot.errors import ConfigError
from bot.utils import atomic_write_json, load_json, normalize_ws, parse_iso, to_iso, utcnow

log = logging.getLogger(__name__)

TOOLS_SCHEMA_VERSION = 1
ACCESS_STATUSES = ("free", "vpn", "sanctioned", "blocked", "unknown")
DEFAULT_STALE_DAYS = 60


def _norm(value: Any) -> str:
    return normalize_ws(value).lower()


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")


class ToolsKB:
    def __init__(self, path: Path, data: dict[str, Any] | None = None) -> None:
        self.path = Path(path)
        self.data = copy.deepcopy(data) if isinstance(data, dict) else {"schema_version": TOOLS_SCHEMA_VERSION, "tools": []}
        self.data.setdefault("schema_version", TOOLS_SCHEMA_VERSION)
        if not isinstance(self.data.get("tools"), list):
            self.data["tools"] = []
        self.data.setdefault("stale_after_days", DEFAULT_STALE_DAYS)
        self.data.setdefault("updated_at", None)

    @classmethod
    def load(cls, path: Path) -> "ToolsKB":
        path = Path(path)
        if not path.exists():
            return cls(path, None)
        try:
            raw = load_json(path, None)
        except (ValueError, OSError) as exc:
            log.error("Could not read tools KB %s: %s", path, exc)
            raw = None
        if not isinstance(raw, dict):
            return cls(path, None)
        return cls(path, raw)

    def save(self) -> None:
        self.data["schema_version"] = TOOLS_SCHEMA_VERSION
        self.data["updated_at"] = to_iso(utcnow())
        atomic_write_json(self.path, self.data)

    # -- query ------------------------------------------------------------
    @property
    def tools(self) -> list[dict[str, Any]]:
        return [tool for tool in self.data.get("tools", []) if isinstance(tool, dict)]

    def stale_days(self) -> int:
        try:
            return max(1, int(self.data.get("stale_after_days", DEFAULT_STALE_DAYS)))
        except (TypeError, ValueError):
            return DEFAULT_STALE_DAYS

    def find(self, query: str) -> dict[str, Any] | None:
        """Find by id, unique id prefix, or exact (case-insensitive) name."""
        raw = str(query or "").strip()
        if not raw:
            return None
        lowered = _norm(raw)
        for tool in self.tools:
            if _norm(tool.get("id")) == lowered:
                return tool
        for tool in self.tools:
            if lowered in {_norm(tool.get("name")), _norm(tool.get("name_fa"))}:
                return tool
        matches = [tool for tool in self.tools if _norm(tool.get("id")).startswith(lowered)]
        return matches[0] if len(matches) == 1 else None

    def is_fresh(self, tool: dict[str, Any], now: datetime | None = None) -> bool:
        """verified=True and verified_at is at most stale_after_days old."""
        if not bool(tool.get("verified")):
            return False
        verified_at = parse_iso(tool.get("verified_at"))
        if verified_at is None:
            return False
        now = now or utcnow()
        age_days = (now - verified_at).total_seconds() / 86400.0
        return 0 <= age_days <= self.stale_days()

    def is_access_verified(self, tool: dict[str, Any], now: datetime | None = None) -> bool:
        """Safe for the writer to assert Iran-access status from this entry."""
        status = str(tool.get("access_iran") or "unknown").strip().lower()
        return status in ACCESS_STATUSES and status != "unknown" and self.is_fresh(tool, now)

    def stale_tools(self, now: datetime | None = None) -> list[dict[str, Any]]:
        return [tool for tool in self.tools if not self.is_fresh(tool, now)]

    def for_dashboard(self, now: datetime | None = None) -> list[dict[str, Any]]:
        now = now or utcnow()
        rows: list[dict[str, Any]] = []
        for tool in self.tools:
            row = copy.deepcopy(tool)
            row["fresh"] = self.is_fresh(tool, now)
            row["stale"] = not row["fresh"]
            row["access_verified"] = self.is_access_verified(tool, now)
            rows.append(row)
        return rows

    # -- mutations --------------------------------------------------------
    def verify(
        self,
        query: str,
        *,
        access_status: str | None = None,
        note: str | None = None,
        now: datetime | None = None,
        by: str = "admin",
    ) -> dict[str, Any]:
        """Mark a tool as manually verified today, optionally updating status/note."""
        tool = self.find(query)
        if tool is None:
            raise ConfigError(f"ابزار «{query}» در tools.json پیدا نشد.")
        if access_status is not None:
            status = str(access_status).strip().lower()
            if status not in ACCESS_STATUSES:
                raise ConfigError("وضعیت دسترسی نامعتبر است. مقدارهای مجاز: " + "، ".join(ACCESS_STATUSES))
            tool["access_iran"] = status
        if note is not None and str(note).strip():
            tool["access_note"] = str(note).strip()[:500]
        now = now or utcnow()
        tool["verified"] = True
        tool["verified_at"] = now.date().isoformat()
        tool["verified_by"] = by
        self.save()
        return tool

    def add(self, payload: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
        """Add a new tool (used by future dashboard/command flows and tests)."""
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ConfigError("نام ابزار لازم است.")
        tool_id = _slug(str(payload.get("id") or name))
        if not tool_id:
            raise ConfigError("شناسه‌ی ابزار نامعتبر است.")
        if self.find(tool_id) is not None:
            raise ConfigError(f"ابزار با شناسه‌ی «{tool_id}» از قبل وجود دارد.")
        status = str(payload.get("access_iran") or "unknown").strip().lower()
        if status not in ACCESS_STATUSES:
            raise ConfigError("وضعیت دسترسی نامعتبر است: " + status)
        tool = {
            "id": tool_id,
            "name": name,
            "name_fa": str(payload.get("name_fa") or "").strip(),
            "category": str(payload.get("category") or "").strip(),
            "what": str(payload.get("what") or "").strip(),
            "price": str(payload.get("price") or "").strip(),
            "access_iran": status,
            "access_note": str(payload.get("access_note") or "").strip(),
            "alternatives": [str(item) for item in (payload.get("alternatives") or []) if str(item).strip()],
            "url": str(payload.get("url") or "").strip(),
            "verified": False,
            "verified_at": None,
        }
        self.data["tools"].append(tool)
        self.save()
        return tool
