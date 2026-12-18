"""Admin bot bridge: getUpdates polling → command parsing → replies.

GitHub Actions has no always-on server, so every publish run calls getUpdates
once (after a best-effort deleteWebhook). Only messages from the configured
admin chat (and optional allowed user ids) are executed. The persisted
``admin_offset`` in state.json makes sure an update is never applied twice.

The transport is configurable: admin.transport = telegram | bale.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

from bot.admin.service import CommandResult, apply_admin_command
from bot.admin.transport import send_admin_text
from bot.admin.texts import UNKNOWN_COMMAND_FA
from bot.config import Config
from bot.errors import BotError, PlatformError
from bot.platforms.botapi import BotApiClient
from bot.queue import QueueStore
from bot.scheduling import parse_local_datetime
from bot.state import StateStore
from bot.tools_kb import ACCESS_STATUSES
from bot.utils import to_iso, utcnow

log = logging.getLogger(__name__)

COMMAND_RE = re.compile(r"^[a-z0-9_]+$")
ALIASES = {"start": "help", "approve": "ok", "delete": "skip", "rm": "skip"}


class CommandParseError(BotError):
    """The admin sent a known command with missing/invalid arguments."""


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------
def parse_admin_command(text: str, bot_username: str = "") -> tuple[str, str] | None:
    """'/skip@LuminaBot p_123 bale' -> ('skip', 'p_123 bale').

    Returns None for non-commands and for commands addressed to another bot.
    """
    raw = str(text or "").strip()
    if raw.startswith("#"):
        # Owner-friendly hashtag commands: #idea / #test / #note
        match = re.match(r"^#(idea|test|note)(?:\s+(.*))?$", raw, flags=re.IGNORECASE | re.DOTALL)
        if not match:
            return None
        return match.group(1).lower(), (match.group(2) or "").strip()
    if not raw.startswith("/"):
        return None
    parts = raw.split(maxsplit=1)
    head = parts[0][1:]
    args = parts[1].strip() if len(parts) > 1 else ""
    if "@" in head:
        name, _, target = head.partition("@")
        if bot_username and target and target.lower() != bot_username.lower():
            return None
        head = name
    head = head.strip().lower()
    if not head or not COMMAND_RE.match(head):
        return None
    return ALIASES.get(head, head), args


def build_command_request(cmd: str, args: str, cfg: Config) -> tuple[str, dict[str, Any]]:
    """Map a slash command + raw args to (action, params) for the service."""
    cmd = str(cmd or "").strip().lower()
    args = str(args or "").strip()
    tokens = args.split()

    if cmd in ("help", "status", "queue", "platforms"):
        return cmd, {}

    if cmd in ("pause", "resume"):
        return cmd, {"platform": tokens[0] if tokens else None}

    if cmd in ("skip", "now", "preview", "ok", "reject", "pin"):
        if not tokens:
            raise CommandParseError(f"❌ شناسه‌ی پست را وارد کن. مثال: /{cmd} p_20261216_ab12cd")
        params: dict[str, Any] = {"post_id": tokens[0]}
        if len(tokens) > 1:
            params["platform"] = tokens[1]
        if cmd == "skip" and len(tokens) > 2:
            params["reason"] = "admin skip: " + " ".join(tokens[2:])[:200]
        return cmd, params

    if cmd == "edit":
        parts = args.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            raise CommandParseError("✏️ مثال درست: <code>/edit p_20261216_ab12cd متن جدید پست</code>")
        return "edit", {"post_id": parts[0], "text": parts[1].strip()}

    if cmd == "note":
        if not args:
            raise CommandParseError("📝 مثال: <code>/note کمتر خبر، بیشتر آموزش</code> یا <code>#note ...</code>")
        return "note", {"text": args}

    if cmd in ("idea", "test"):
        if not args:
            label = "ایده" if cmd == "idea" else "متن آزمایشی"
            raise CommandParseError(
                f"💡 {label} را بعد از دستور بنویس. مثال: <code>/{cmd} یک ایدهٔ کوتاه برای پست امروز</code> یا <code>#{cmd} ...</code>"
            )
        return cmd, {"text": args, "kind": cmd}

    if cmd == "reschedule":
        parts = args.split(maxsplit=1)
        if len(parts) < 2:
            raise CommandParseError("⏰ مثال: <code>/reschedule p_20261216_ab12cd 2026-12-18 18:30</code>")
        stamp = parse_local_datetime(cfg, parts[1].strip())
        if stamp is None:
            raise CommandParseError("❌ زمان نامعتبر است. قالب درست: <code>2026-12-18 18:30</code> (به وقت تهران)")
        return "reschedule", {"post_id": parts[0], "at": to_iso(stamp)}

    if cmd in ("verify", "verify_tool"):
        if not tokens:
            raise CommandParseError("🔧 مثال: <code>/verify chatgpt free</code>")
        params = {"tool_id": tokens[0]}
        if len(tokens) > 1:
            status = tokens[1].lower()
            if status not in ACCESS_STATUSES:
                raise CommandParseError("❌ وضعیت دسترسی نامعتبر است. مقدارهای مجاز: " + "، ".join(ACCESS_STATUSES))
            params["status"] = status
        return "verify_tool", params

    if cmd == "report":
        kind = tokens[0].lower() if tokens else "daily"
        if kind not in ("daily", "weekly"):
            raise CommandParseError("📊 نوع گزارش باید <code>daily</code> یا <code>weekly</code> باشد. مثال: <code>/report weekly</code>")
        return "report", {"kind": kind}

    if cmd == "growth":
        if len(tokens) < 2:
            raise CommandParseError("📈 مثال: <code>/growth telegram 120</code>")
        try:
            members = int(tokens[1])
        except ValueError as exc:
            raise CommandParseError("❌ تعداد اعضا باید عدد صحیح نامنفی باشد. مثال: <code>/growth telegram 120</code>") from exc
        if members < 0:
            raise CommandParseError("❌ تعداد اعضا نباید منفی باشد.")
        return "growth", {"platform": tokens[0].lower(), "members": members}

    return cmd, {"args": args}


# ---------------------------------------------------------------------------
# Update handling
# ---------------------------------------------------------------------------
def _chat_matches(cfg: Config, chat_id: Any) -> bool:
    admin = cfg.admin_chat_id()
    if not admin or chat_id is None:
        return False
    return str(chat_id).strip() == admin.strip()


def _sender_allowed(cfg: Config, message: dict[str, Any]) -> bool:
    allowed = {str(item).strip() for item in cfg.get_list("admin.allowed_user_ids", []) if str(item).strip()}
    if not allowed:
        return True
    sender = (message.get("from") or {}).get("id")
    return sender is not None and str(sender).strip() in allowed


def handle_admin_update(
    cfg: Config,
    state: StateStore,
    queue: QueueStore,
    client: BotApiClient | None,
    update: dict[str, Any],
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> CommandResult | None:
    """Handle one update. Returns the CommandResult if the admin command ran."""
    now = now or utcnow()
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    chat = message.get("chat") or {}
    if not _chat_matches(cfg, chat.get("id")):
        log.debug("[admin] ignored message from non-admin chat %s", chat.get("id"))
        return None
    if not _sender_allowed(cfg, message):
        log.warning("[admin] ignored message from a non-allowed user id")
        return None
    text = str(message.get("text") or message.get("caption") or "").strip()
    parsed = parse_admin_command(text, str((client and getattr(client, "bot_username", "")) or ""))
    if parsed is None:
        return None
    cmd, args = parsed
    try:
        action, params = build_command_request(cmd, args, cfg)
    except CommandParseError as exc:
        result = CommandResult(False, str(exc))
    else:
        if action in ("help", "status", "queue", "platforms", "preview"):
            # Commands still run even while paused.
            pass
        result = apply_admin_command(action, params, cfg, state, queue, now=now, by="admin_bot", dry_run=dry_run)
    send_admin_text(cfg, client, result.message, plain=result.plain, dry_run=dry_run)
    log.info("[admin] /%s -> ok=%s", cmd, result.ok)
    return result


def poll_admin_updates(
    cfg: Config,
    state: StateStore,
    queue: QueueStore,
    client: BotApiClient | None,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    max_updates: int | None = None,
) -> dict[str, Any]:
    """Fetch and process pending admin updates once. Never raises."""
    info: dict[str, Any] = {"handled": 0, "ignored": 0, "offset": state.get_admin_offset(), "errors": []}
    if client is None:
        info["errors"].append("admin bot client is not configured (missing token)")
        return info
    if not cfg.admin_chat_id():
        info["errors"].append("admin.chat_id is empty")
        return info
    if dry_run:
        info["errors"].append("dry-run: admin updates not polled")
        return info

    if cfg.get_bool("admin.auto_delete_webhook", True):
        try:
            client.delete_webhook()
        except PlatformError as exc:
            # Some Bot API clones do not implement deleteWebhook; harmless.
            log.info("[admin] deleteWebhook skipped/failed: %s", exc)

    offset = state.get_admin_offset()
    new_offset = offset
    try:
        updates = client.get_updates(
            offset,
            limit=cfg.get_int("admin.update_limit", 50),
            timeout=0,
            allowed_updates=["message"] if cfg.get_bool("admin.send_allowed_updates", False) else None,
        )
    except PlatformError as exc:
        info["errors"].append(f"getUpdates failed: {exc}")
        log.warning("[admin] getUpdates failed: %s", exc)
        return info

    limit_run = max(1, int(max_updates if max_updates is not None else cfg.get_int("admin.max_updates_per_run", 20)))
    processed = 0
    now = now or utcnow()
    for update in updates:
        if processed >= limit_run:
            break
        try:
            update_id = int(update.get("update_id"))
        except (TypeError, ValueError):
            continue
        # Only advance the persisted offset for updates we actually looked at;
        # leftovers are fetched again next run.
        result = handle_admin_update(cfg, state, queue, client, update, now=now, dry_run=dry_run)
        processed += 1
        new_offset = max(new_offset, update_id + 1)
        if result is None:
            info["ignored"] += 1
        else:
            info["handled"] += 1

    if new_offset > offset:
        state.set_admin_offset(new_offset, now=now)
        info["offset"] = new_offset
    return info
