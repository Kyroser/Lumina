"""Process dashboard command files (data/commands/*.json).

The encrypted dashboard cannot talk to GitHub Actions directly. Instead it
commits a tiny JSON file into ``data/commands/`` through the GitHub REST API.
The "Process dashboard commands" workflow (push-triggered + safety cron) runs
this processor, which:

  1. validates the file (schema, known action, params is an object),
  2. applies it through the same service the admin bot uses,
  3. moves it to ``data/commands/archive/`` with the result attached,
  4. logs the outcome in state.json (shown in the dashboard as command log).

A malformed file is archived as rejected, never retried forever.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from bot.admin.service import HANDLERS, CommandResult, apply_admin_command
from bot.config import Config
from bot.queue import QueueStore
from bot.state import StateStore
from bot.utils import atomic_write_json, load_json, parse_iso, to_iso, truncate, utcnow

log = logging.getLogger(__name__)

COMMAND_SCHEMA_VERSION = 1
MAX_COMMAND_FILE_BYTES = 50_000
ARCHIVE_KEEP = 300

# Actions accepted from the dashboard. Read-only ones are fine too (they just
# log their reply) but the dashboard normally only writes mutations.
ALLOWED_ACTIONS = set(HANDLERS) | {"reject", "resume"}


@dataclass
class ProcessedCommand:
    file: str
    id: str
    action: str
    ok: bool
    message: str
    archived_as: str


def _archive_name(name: str) -> str:
    return name if name.endswith(".json") else f"{name}.json"


def _reject(reason: str, name: str) -> ProcessedCommand:
    return ProcessedCommand(file=name, id=Path(name).stem, action="invalid", ok=False, message=reason, archived_as="")


def validate_command_file(raw: Any, name: str) -> tuple[dict[str, Any] | None, str]:
    """Return (normalised command, error message)."""
    if not isinstance(raw, dict):
        return None, "ساختار فایل فرمان باید یک شیء JSON باشد."
    action = str(raw.get("action") or "").strip().lower()
    if not action:
        return None, "فیلد action خالی است."
    if action not in ALLOWED_ACTIONS:
        return None, f"دستور «{truncate(action, 40)}» شناخته‌شده نیست."
    params = raw.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return None, "فیلد params باید یک شیء JSON باشد."
    # Guard against absurd payloads (an edit text is the only large field).
    for key, value in params.items():
        if isinstance(value, str) and len(value) > 5000:
            params[key] = value[:5000]
    created_raw = raw.get("created_at")
    if created_raw is not None and parse_iso(created_raw) is None:
        return None, "فیلد created_at تاریخ ISO معتبر نیست."
    command_id = str(raw.get("id") or Path(name).stem)[:120]
    return {
        "id": command_id,
        "action": action,
        "params": params,
        "source": str(raw.get("source") or "dashboard")[:40],
        "created_at": to_iso(parse_iso(created_raw)) if created_raw else None,
        "schema_version": int(raw.get("schema_version") or COMMAND_SCHEMA_VERSION),
    }, ""


def prune_archive(archive_dir: Path, keep: int = ARCHIVE_KEEP) -> int:
    if not archive_dir.exists():
        return 0
    files = sorted(archive_dir.glob("*.json"))
    removed = 0
    while len(files) > max(1, int(keep)):
        oldest = files.pop(0)
        try:
            oldest.unlink()
            removed += 1
        except OSError:
            break
    return removed


def process_commands(
    cfg: Config,
    state: StateStore,
    queue: QueueStore,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    max_files: int = 50,
) -> list[ProcessedCommand]:
    """Process pending command files. The caller saves state/queue afterwards."""
    now = now or utcnow()
    commands_dir = cfg.path("commands_dir")
    archive_dir = cfg.path("commands_archive")
    if not commands_dir.exists():
        return []
    files = sorted(path for path in commands_dir.glob("*.json") if path.is_file())
    results: list[ProcessedCommand] = []

    for path in files[: max(1, int(max_files))]:
        name = path.name
        archive_path = archive_dir / _archive_name(name)
        raw: Any = None
        error = ""
        try:
            if path.stat().st_size > MAX_COMMAND_FILE_BYTES:
                error = "حجم فایل فرمان بیش از حد مجاز است."
            else:
                raw = load_json(path, None)
        except (ValueError, OSError) as exc:
            error = f"فایل JSON خوانده نشد: {truncate(str(exc), 160)}"

        result: CommandResult
        action = "invalid"
        command_id = path.stem
        params: dict[str, Any] = {}
        source = "dashboard"
        created_at = None
        if error:
            result = CommandResult(False, "❌ " + error)
        else:
            command, error = validate_command_file(raw, name)
            if command is None:
                result = CommandResult(False, "❌ " + error)
            else:
                action = command["action"]
                command_id = command["id"]
                params = command["params"]
                source = command["source"]
                created_at = command["created_at"]
                result = apply_admin_command(action, params, cfg, state, queue, now=now, by="dashboard", dry_run=dry_run)

        archived = ProcessedCommand(
            file=name,
            id=command_id,
            action=action,
            ok=result.ok,
            message=result.message,
            archived_as=str(archive_path.relative_to(cfg.root)) if archive_path.is_relative_to(cfg.root) else str(archive_path),
        )
        results.append(archived)
        log.info("[commands] %s %s -> ok=%s: %s", name, action, result.ok, truncate(result.message, 160))

        if dry_run:
            continue

        record = {
            "schema_version": COMMAND_SCHEMA_VERSION,
            "id": command_id,
            "action": action,
            "params": params,
            "source": source,
            "created_at": created_at,
            "processed_at": to_iso(now),
            "result": {
                "ok": result.ok,
                "message": truncate(result.message, 1500),
                "changed": list(result.changed),
            },
        }
        atomic_write_json(archive_path, record)
        try:
            path.unlink()
        except OSError as exc:  # pragma: no cover - filesystem edge case
            log.error("[commands] processed %s but could not delete it: %s", name, exc)
        state.record_command(command_id, action, result.ok, result.message, now=now, by=source)
        if result.ok:
            state.bump("commands")

    if not dry_run:
        prune_archive(archive_dir)
    return results
