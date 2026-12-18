"""Admin command service shared by the admin bot and the dashboard commands.

``apply_admin_command(action, params, cfg, state, queue, now, by)`` returns a
``CommandResult`` whose ``message`` is the Persian reply shown in the admin
chat (or stored with the archived dashboard command). Handlers only mutate
the in-memory StateStore / QueueStore / tools.json; callers save afterwards.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from bot.admin.texts import (
    ACCESS_LABELS_FA,
    HEALTH_LABELS_FA,
    HELP_TEXT,
    STATUS_LABELS_FA,
    UNKNOWN_COMMAND_FA,
)
from bot.approvals import approval_mode_summary
from bot.config import Config
from bot.errors import ConfigError, PlatformError
from bot.models import (
    STATUS_AWAITING_APPROVAL,
    STATUS_NEEDS_IMAGE,
    Post,
    Variant,
)
from bot.platforms import PUBLISHERS
from bot.queue import QueueStore
from bot.rendering import render_plain
from bot.scheduling import format_local_short, parse_local_datetime
from bot.state import StateStore
from bot.tools_kb import ACCESS_STATUSES, ToolsKB
from bot.utils import escape_html, parse_iso, to_iso, truncate, utcnow

log = logging.getLogger(__name__)


@dataclass
class CommandResult:
    ok: bool
    message: str
    changed: tuple[str, ...] = ()
    plain: bool = False


Handler = Callable[[Config, StateStore, QueueStore, dict[str, Any], datetime, str], CommandResult]

# True while a dry-run command executes (e.g. /report must not write files).
_DRY_RUN: ContextVar[bool] = ContextVar("lumina_admin_dry_run", default=False)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _fail(message: str) -> CommandResult:
    return CommandResult(False, message)


def _ok(message: str, changed: tuple[str, ...] = (), *, plain: bool = False) -> CommandResult:
    return CommandResult(True, message, changed, plain)


def _platform_param(cfg: Config, params: dict[str, Any]) -> tuple[str | None, str | None]:
    raw = params.get("platform")
    if raw is None:
        return None, None
    value = str(raw).strip().lower()
    if value in ("", "all", "*"):
        return None, None
    if value not in cfg.platform_names():
        valid = "، ".join(cfg.platform_names())
        return None, f"❌ پلتفرم «{escape_html(value)}» شناخته‌شده نیست. پلتفرم‌های معتبر: {valid}"
    return value, None


def _post_param(queue: QueueStore, params: dict[str, Any]) -> tuple[Post | None, str | None]:
    raw = str(params.get("post_id") or "").strip()
    if not raw:
        return None, "❌ شناسه‌ی پست را وارد کن. مثال: /skip p_20261216_ab12cd"
    post = queue.find(raw)
    if post is None:
        return None, f"❌ پستی با شناسه‌ی <code>{escape_html(raw)}</code> پیدا نشد."
    return post, None


def _target_variants(post: Post, platform: str | None, statuses: set[str] | None = None) -> list[Variant]:
    result = []
    for variant in post.variants.values():
        if platform and variant.platform != platform:
            continue
        if statuses is not None and variant.status not in statuses:
            continue
        result.append(variant)
    return result


def _no_variant_message(platform: str, post: Post) -> str:
    return f"❌ پست <code>{escape_html(post.id)}</code> نسخه‌ای برای پلتفرم <b>{escape_html(platform)}</b> ندارد."


def _platform_list(cfg: Config) -> str:
    return "، ".join(cfg.platform_names())


# ---------------------------------------------------------------------------
# Read-only commands
# ---------------------------------------------------------------------------
def _cmd_help(cfg, state, queue, params, now, by) -> CommandResult:
    return _ok(HELP_TEXT, plain=True)


def _cmd_status(cfg, state, queue, params, now, by) -> CommandResult:
    lines: list[str] = [
        f"<b>📊 وضعیت {escape_html(cfg.name)}</b> — {escape_html(format_local_short(cfg, now))} (تهران)",
    ]
    lines.append(
        f"⏸ توقف کلی: {'بله' if state.paused else 'خیر'} | 🤖 تأیید: {escape_html(approval_mode_summary(cfg, state, now))}"
    )
    live = queue.live()
    approvals = sum(1 for post in live for variant in post.variants.values() if variant.status == STATUS_AWAITING_APPROVAL)
    needs_image = sum(1 for post in live for variant in post.variants.values() if variant.status == STATUS_NEEDS_IMAGE)
    lines.append(
        f"📦 پست‌های فعال در صف: <b>{len(live)}</b> (در انتظار تأیید: {approvals}، نیاز به عکس: {needs_image})"
    )

    today = cfg.local_day(now)
    daily = state.daily_counts(today)
    published = daily.get("published", {})
    enabled = cfg.enabled_platforms()
    if enabled:
        pub_text = "، ".join(f"{name}={published.get(name, 0)}" for name in enabled)
    else:
        pub_text = "—"
    lines.append(f"✅ منتشرشده‌ی امروز: {pub_text}")

    next_lines: list[str] = []
    for platform in enabled:
        nxt = queue.next_for_platform(platform)
        if nxt is None:
            next_lines.append(f"• {platform}: موردی در صف نیست")
            continue
        post, variant = nxt
        title = escape_html(truncate(post.title or post.id, 60))
        label = STATUS_LABELS_FA.get(variant.status, variant.status)
        next_lines.append(
            f"• {platform}: {escape_html(format_local_short(cfg, variant.scheduled_at))} — {escape_html(label)} — {title}"
        )
    lines.append("⏭ مورد بعدی هر پلتفرم:\n" + ("\n".join(next_lines) if next_lines else "—"))

    health_lines: list[str] = []
    for platform in cfg.platform_names():
        if platform not in enabled:
            continue
        health = state.platform_health(platform)
        status = str(health.get("status") or "unknown")
        paused_flag = state.is_platform_paused(platform)
        health_lines.append(
            f"• {platform}: {HEALTH_LABELS_FA.get(status, status)}" + (" | ⏸ متوقف" if paused_flag else "")
        )
    if health_lines:
        lines.append("🩺 پلتفرم‌ها:\n" + "\n".join(health_lines))

    quota = state.quota_day(today)
    if quota:
        lines.append("🤖 مصرف هوش مصنوعی امروز: " + "، ".join(f"{key}={value}" for key, value in quota.items()))
    if state.recent_notes(1):
        lines.append("📝 آخرین یادداشت: " + escape_html(truncate(state.recent_notes(1)[0].get("text", ""), 120)))
    return _ok("\n".join(lines))


def _cmd_queue(cfg, state, queue, params, now, by) -> CommandResult:
    try:
        limit = max(1, min(20, int(params.get("limit") or 10)))
    except (TypeError, ValueError):
        limit = 10
    rows = queue.upcoming(limit)
    if not rows:
        return _ok("📭 صف خالی است؛ موردی در انتظار انتشار نیست.")
    lines = [f"🗂 <b>{len(rows)} مورد بعدی صف</b>:"]
    for index, (post, variant) in enumerate(rows, start=1):
        label = STATUS_LABELS_FA.get(variant.status, variant.status)
        title = escape_html(truncate(post.title or post.id, 70))
        angle = escape_html(truncate(post.angle or "—", 40))
        lines.append(
            f"{index}) <code>{escape_html(post.id)}</code> | {escape_html(variant.platform)} | "
            f"{escape_html(format_local_short(cfg, variant.scheduled_at))} | {escape_html(label)} | "
            f"نوع: {escape_html(post.type)} | زاویه: {angle}\n   {title}"
        )
    return _ok("\n".join(lines))


def _cmd_platforms(cfg, state, queue, params, now, by) -> CommandResult:
    lines = ["<b>🧩 وضعیت پلتفرم‌ها</b>"]
    enabled = set(cfg.enabled_platforms())
    for name in cfg.platform_names():
        is_enabled = name in enabled
        installed = name in PUBLISHERS
        bits = [f"<b>{escape_html(name)}</b>", "فعال" if is_enabled else "غیرفعال"]
        if is_enabled and not installed:
            bits.append("(آداپتر ناشناخته/موجود نیست)")
        if str(cfg.platform_cfg(name).get("mode") or "").strip().lower() == "assisted":
            bits.append("حالت: آمادهٔ انتشار دستی")
        if state.is_platform_paused(name):
            bits.append("⏸ متوقف")
        health = state.platform_health(name)
        status = str(health.get("status") or "unknown")
        bits.append(f"سلامت: {HEALTH_LABELS_FA.get(status, status)}")
        if health.get("checked_at"):
            bits.append(f"بررسی: {format_local_short(cfg, health.get('checked_at'))}")
        lines.append("• " + " | ".join(bits))
        if not health.get("ok") and health.get("message"):
            lines.append("   ↳ " + escape_html(truncate(health.get("message"), 140)))
    lines.append(f"🤖 ربات ادمین: {escape_html(cfg.admin_transport())}")
    if state.paused:
        lines.append("⏸ توقف کلی فعال است؛ با /resume و بدون نام پلتفرم آن را بردار.")
    return _ok("\n".join(lines))


def _cmd_preview(cfg, state, queue, params, now, by) -> CommandResult:
    post, error = _post_param(queue, params)
    if error:
        return _fail(error)
    platform, perror = _platform_param(cfg, params)
    if perror:
        return _fail(perror)
    variant: Variant | None = None
    if platform:
        variant = post.variants.get(platform)
        if variant is None:
            return _fail(_no_variant_message(platform, post))
    else:
        live = [item for item in post.variants.values() if item.is_live]
        if live:
            variant = live[0]
        elif post.variants:
            variant = next(iter(post.variants.values()))
    signature = str(cfg.get("channel.signature") or "")
    text = render_plain(post, variant, signature=signature, include_polls=True)
    title = post.title or post.id
    header = [
        "👁 پیش‌نمایش",
        f"🆔 {post.id} | پلتفرم: {variant.platform if variant else '—'} | وضعیت: {STATUS_LABELS_FA.get(variant.status, '—') if variant else '—'}",
        f"⏰ {format_local_short(cfg, variant.scheduled_at) if variant else '—'}",
        "— — —",
    ]
    return CommandResult(True, "\n".join(header) + "\n" + text, plain=True)


# ---------------------------------------------------------------------------
# State commands
# ---------------------------------------------------------------------------
def _set_paused(cfg, state, params, now, value: bool) -> CommandResult:
    platform, error = _platform_param(cfg, params)
    if error:
        return _fail(error)
    state.set_paused(value, platform, now)
    if platform:
        if value:
            return _ok(f"⏸ انتشار در پلتفرم <b>{escape_html(platform)}</b> متوقف شد. با <code>/resume {escape_html(platform)}</code> ادامه بده.", ("state",))
        return _ok(f"▶️ انتشار در پلتفرم <b>{escape_html(platform)}</b> از سر گرفته شد.", ("state",))
    if value:
        return _ok("⏸ انتشار همه‌ی پلتفرم‌ها متوقف شد. دستورها و گزارش‌ها همچنان کار می‌کنند؛ با /resume ادامه بده.", ("state",))
    return _ok("▶️ انتشار همه‌ی پلتفرم‌ها از سر گرفته شد.", ("state",))


def _cmd_pause(cfg, state, queue, params, now, by) -> CommandResult:
    return _set_paused(cfg, state, params, now, True)


def _cmd_resume(cfg, state, queue, params, now, by) -> CommandResult:
    return _set_paused(cfg, state, params, now, False)


def _cmd_note(cfg, state, queue, params, now, by) -> CommandResult:
    text = str(params.get("text") or "").strip()
    if not text:
        return _fail("📝 متن یادداشت خالی است. مثال: <code>/note کمتر خبر، بیشتر آموزش</code>")
    note = state.add_note(text, source=by, limit=cfg.get_int("admin.notes_limit", 20), now=now)
    return _ok(
        f"📝 یادداشت ثبت شد و در برنامه‌ریزی بعدی لحاظ می‌شود:\n«{escape_html(truncate(note['text'], 200))}»",
        ("state",),
    )


# ---------------------------------------------------------------------------
# Owner input commands (/idea, /test and #idea / #test)
# ---------------------------------------------------------------------------
def _owner_input_command(cfg, state, queue, params, now, by, *, kind: str) -> CommandResult:
    text = str(params.get("text") or "").strip()
    if not text:
        return _fail("💡 متن ورودی خالی است. مثال: <code>/idea یک ایدهٔ کوتاه برای پست</code>")
    from bot.content import create_owner_post

    dry_run = bool(_DRY_RUN.get())
    outcome = create_owner_post(
        cfg, state, queue, text, kind=kind, by=by, now=now, dry_run=dry_run,
    )
    if not outcome.get("ok"):
        return _fail("❌ " + escape_html(str(outcome.get("error") or "ساخت پست ممکن نشد.")))
    post = outcome["post"]
    report = outcome.get("report") or {}
    targets = list(outcome.get("targets") or [])
    slots = dict(outcome.get("slots") or {})
    lines: list[str] = []
    if dry_run:
        lines.append("🧪 پیش‌نمایش (dry-run) — چیزی در صف یا وضعیت ذخیره نشد:")
    elif kind == "test":
        lines.append("🧪 ورودی آزمایشی مالک ثبت شد و در صف «در انتظار تأیید» قرار گرفت:")
    else:
        lines.append("✅ ایدهٔ مالک ثبت شد و در صف «در انتظار تأیید» قرار گرفت:")
    lines.append(f"🆔 <code>{escape_html(post.id)}</code>")
    lines.append(f"📝 عنوان: {escape_html(post.title)}")
    score = report.get("score")
    lines.append(
        f"🌐 زبان: {escape_html(str(outcome.get('language') or post.language))} | "
        f"امتیاز QC: {escape_html(str(score))} | بازنویسی: {escape_html(str(outcome.get('provider') or 'offline'))}"
    )
    if targets:
        lines.append("📤 پلتفرم‌ها: " + "، ".join(escape_html(name) for name in targets))
        first_slot = slots.get(targets[0])
        if first_slot:
            lines.append("⏰ اولین زمان‌بندی: " + escape_html(format_local_short(cfg, first_slot)) + " (تهران)")
    if not dry_run:
        lines.append(
            f"برای انتشار: <code>/ok {escape_html(post.id)}</code> — "
            f"برای رد: <code>/reject {escape_html(post.id)}</code>"
        )
    warnings = outcome.get("warnings") or []
    if warnings:
        lines.append("⚠️ " + "؛ ".join(escape_html(str(item)) for item in warnings[:4]))
    return CommandResult(True, "\n".join(lines), () if dry_run else ("queue", "state"))


def _cmd_idea(cfg, state, queue, params, now, by) -> CommandResult:
    return _owner_input_command(cfg, state, queue, params, now, by, kind="idea")


def _cmd_test(cfg, state, queue, params, now, by) -> CommandResult:
    return _owner_input_command(cfg, state, queue, params, now, by, kind="test")


# ---------------------------------------------------------------------------
# Queue commands
# ---------------------------------------------------------------------------
def _cmd_skip(cfg, state, queue, params, now, by) -> CommandResult:
    post, error = _post_param(queue, params)
    if error:
        return _fail(error)
    platform, perror = _platform_param(cfg, params)
    if perror:
        return _fail(perror)
    if platform and platform not in post.variants:
        return _fail(_no_variant_message(platform, post))
    reason = str(params.get("reason") or f"admin skip ({by})")
    targets = _target_variants(post, platform)
    live_targets = [variant for variant in targets if variant.is_live]
    if not targets:
        return _fail(f"❌ پست <code>{escape_html(post.id)}</code> مورد فعالی برای حذف ندارد.")
    count = queue.skip(post.id, platform, reason, now)
    if count == 0:
        return _fail(f"ℹ️ پست <code>{escape_html(post.id)}</code> موردی در وضعیت قابل حذف ندارد (شاید قبلاً منتشر یا حذف شده).")
    day = cfg.local_day(now)
    for variant in live_targets:
        state.bump_daily(variant.platform, "skipped", day)
    where = f" پلتفرم <b>{escape_html(platform)}</b>" if platform else " (همه‌ی پلتفرم‌ها)"
    return _ok(f"🗑 پست <code>{escape_html(post.id)}</code>{where} از صف حذف شد ({count} مورد).", ("queue", "state"))


def _cmd_reject(cfg, state, queue, params, now, by) -> CommandResult:
    post, error = _post_param(queue, params)
    if error:
        return _fail(error)
    platform, perror = _platform_param(cfg, params)
    if perror:
        return _fail(perror)
    if platform and platform not in post.variants:
        return _fail(_no_variant_message(platform, post))
    targets = [variant for variant in _target_variants(post, platform) if variant.status in (STATUS_AWAITING_APPROVAL, "queued", STATUS_NEEDS_IMAGE)]
    if not targets:
        return _fail(f"ℹ️ پست <code>{escape_html(post.id)}</code> موردی برای رد کردن ندارد.")
    count = queue.skip(post.id, platform, f"rejected by {by}", now)
    day = cfg.local_day(now)
    for variant in targets:
        state.bump_daily(variant.platform, "skipped", day)
    return _ok(f"🚫 پست <code>{escape_html(post.id)}</code> رد شد ({count} مورد).", ("queue", "state"))


def _cmd_now(cfg, state, queue, params, now, by) -> CommandResult:
    post, error = _post_param(queue, params)
    if error:
        return _fail(error)
    platform, perror = _platform_param(cfg, params)
    if perror:
        return _fail(perror)
    if platform and platform not in post.variants:
        return _fail(_no_variant_message(platform, post))
    outcome = queue.publish_now(post.id, platform, now)
    scheduled = outcome["scheduled"]
    needs_image = outcome["needs_image"]
    if scheduled == 0 and needs_image == 0:
        return _fail(f"ℹ️ پست <code>{escape_html(post.id)}</code> مورد فعالی برای انتشار فوری ندارد.")
    parts: list[str] = []
    if scheduled:
        parts.append(f"⚡ {scheduled} مورد برای انتشار در اجرای بعدی (حداکثر ۱۵ دقیقه) زمان‌بندی شد.")
    if needs_image:
        parts.append(f"🖼 {needs_image} مورد در وضعیت «نیاز به عکس» است و باید اول عکس بگیرد.")
    return _ok(f"پست <code>{escape_html(post.id)}</code>: " + " ".join(parts), ("queue",) if scheduled else ())


def _cmd_ok(cfg, state, queue, params, now, by) -> CommandResult:
    post, error = _post_param(queue, params)
    if error:
        return _fail(error)
    platform, perror = _platform_param(cfg, params)
    if perror:
        return _fail(perror)
    if platform and platform not in post.variants:
        return _fail(_no_variant_message(platform, post))
    count = queue.approve(post.id, platform, by="admin" if by == "admin_bot" else by, now=now)
    if count == 0:
        return _fail(f"ℹ️ پست <code>{escape_html(post.id)}</code> موردی در انتظار تأیید ندارد.")
    return _ok(
        f"✅ پست <code>{escape_html(post.id)}</code> تأیید شد ({count} مورد) و طبق زمان‌بندی منتشر می‌شود.",
        ("queue",),
    )


def _cmd_edit(cfg, state, queue, params, now, by) -> CommandResult:
    post, error = _post_param(queue, params)
    if error:
        return _fail(error)
    text = str(params.get("text") or "").strip()
    if not text:
        return _fail("✏️ متن جدید خالی است. مثال: <code>/edit p_20261216_ab12cd متن تازه‌ی پست</code>")
    platform, perror = _platform_param(cfg, params)
    if perror:
        return _fail(perror)
    if platform and platform not in post.variants:
        return _fail(_no_variant_message(platform, post))
    if not queue.edit_text(post.id, text, platform, now=now):
        return _fail("❌ ویرایش انجام نشد.")
    if platform:
        scope = f" نسخه‌ی <b>{escape_html(platform)}</b>"
    else:
        scope = " (برای همه‌ی پلتفرم‌های در صف)"
    return _ok(
        f"✏️ متن پست <code>{escape_html(post.id)}</code>{scope} ویرایش شد.",
        ("queue",),
    )


def _cmd_reschedule(cfg, state, queue, params, now, by) -> CommandResult:
    post, error = _post_param(queue, params)
    if error:
        return _fail(error)
    platform, perror = _platform_param(cfg, params)
    if perror:
        return _fail(perror)
    if platform and platform not in post.variants:
        return _fail(_no_variant_message(platform, post))
    raw = str(params.get("at") or "").strip()
    if not raw:
        return _fail("⏰ زمان جدید را بده. مثال: <code>/reschedule p_20261216_ab12cd 2026-12-18 18:30</code>")
    stamp = parse_iso(raw) if ("T" in raw or raw.endswith("Z") or "+" in raw) else None
    if stamp is None:
        stamp = parse_local_datetime(cfg, raw)
    if stamp is None:
        return _fail("❌ زمان نامعتبر است. قالب درست: <code>2026-12-18 18:30</code> (به وقت تهران)")
    count = queue.reschedule(post.id, to_iso(stamp), platform, now=now)
    if count == 0:
        return _fail(f"ℹ️ پست <code>{escape_html(post.id)}</code> مورد فعالی برای زمان‌بندی مجدد ندارد.")
    return _ok(
        f"⏰ زمان‌بندی <code>{escape_html(post.id)}</code> به {escape_html(format_local_short(cfg, stamp))} (تهران) تغییر کرد ({count} مورد).",
        ("queue",),
    )


def _cmd_pin(cfg, state, queue, params, now, by) -> CommandResult:
    post, error = _post_param(queue, params)
    if error:
        return _fail(error)
    if not post.is_live:
        return _fail(f"ℹ️ پست <code>{escape_html(post.id)}</code> مورد فعالی در صف ندارد.")
    priority = queue.pin(post.id, now)
    return _ok(
        f"📌 پست <code>{escape_html(post.id)}</code> در اولویت انتشار قرار گرفت (اولویت {priority}).",
        ("queue",),
    )


def _cmd_report(cfg, state, queue, params, now, by) -> CommandResult:
    from bot.reports import REPORT_KINDS, generate_report

    kind = str(params.get("kind") or "daily").strip().lower()
    if kind not in REPORT_KINDS:
        return _fail("❌ نوع گزارش باید daily یا weekly باشد. مثال: <code>/report weekly</code>")
    dry_run = _DRY_RUN.get()
    report = generate_report(
        cfg, state, kind=kind, queue=queue, now=now, write=not dry_run, force=True,
    )
    return CommandResult(
        True,
        str(report.get("summary") or ""),
        ("state", "reports"),
        plain=True,
    )


def _cmd_growth(cfg, state, queue, params, now, by) -> CommandResult:
    platform = str(params.get("platform") or "").strip().lower()
    if platform not in cfg.platform_names():
        return _fail(
            "❌ پلتفرم شناخته‌شده نیست. مقدارهای مجاز: "
            + "، ".join(escape_html(name) for name in cfg.platform_names())
        )
    try:
        members = int(params.get("members"))
    except (TypeError, ValueError):
        return _fail("❌ تعداد اعضا باید عدد صحیح نامنفی باشد. مثال: <code>/growth telegram 120</code>")
    if members < 0:
        return _fail("❌ تعداد اعضا نباید منفی باشد.")
    day = cfg.local_day(now)
    growth = state.data.get("growth") if isinstance(state.data.get("growth"), dict) else {}
    previous: int | None = None
    previous_day = ""
    for old_day in sorted(growth):
        bucket = growth.get(old_day)
        if old_day < day and isinstance(bucket, dict) and platform in bucket:
            try:
                previous = int(bucket[platform])
                previous_day = old_day
            except (TypeError, ValueError):
                continue
    state.record_growth(day, platform, members)
    delta = None if previous is None else members - previous
    text = f"📈 رشد <b>{escape_html(platform)}</b> ثبت شد: <b>{members}</b> عضو در {escape_html(day)}"
    if previous is not None:
        text += f" (قبلی {previous} در {escape_html(previous_day)}، تغییر {delta:+d})"
    else:
        text += " (اولین ثبت رشد این پلتفرم)"
    return _ok(text, ("state",))


def _cmd_verify(cfg, state, queue, params, now, by) -> CommandResult:
    query = str(params.get("tool_id") or params.get("tool") or params.get("query") or "").strip()
    if not query:
        return _fail("🔧 شناسه‌ی ابزار را بده. مثال: <code>/verify chatgpt free</code>")
    status = params.get("status")
    if status is not None:
        status = str(status).strip().lower() or None
        if status and status not in ACCESS_STATUSES:
            return _fail("❌ وضعیت دسترسی نامعتبر است. مقدارهای مجاز: " + "، ".join(ACCESS_STATUSES))
    kb = ToolsKB.load(cfg.path("tools"))
    try:
        tool = kb.verify(
            query,
            access_status=status,
            note=params.get("note"),
            now=now,
            by=by,
        )
    except ConfigError as exc:
        return _fail("❌ " + escape_html(str(exc)))
    state.set_tool_check(str(tool.get("id") or query), str(tool.get("access_iran") or "unknown"), now=now, by=by)
    label = ACCESS_LABELS_FA.get(str(tool.get("access_iran") or "unknown"), str(tool.get("access_iran")))
    name = str(tool.get("name") or tool.get("id"))
    return _ok(
        f"✅ ابزار <b>{escape_html(name)}</b> تأییدشده ثبت شد.\nوضعیت دسترسی از ایران: <b>{escape_html(label)}</b>\nتاریخ تأیید: {escape_html(str(tool.get('verified_at') or ''))}",
        ("tools", "state"),
    )


HANDLERS: dict[str, Handler] = {
    "help": _cmd_help,
    "status": _cmd_status,
    "queue": _cmd_queue,
    "platforms": _cmd_platforms,
    "preview": _cmd_preview,
    "pause": _cmd_pause,
    "resume": _cmd_resume,
    "note": _cmd_note,
    "skip": _cmd_skip,
    "reject": _cmd_reject,
    "now": _cmd_now,
    "ok": _cmd_ok,
    "edit": _cmd_edit,
    "reschedule": _cmd_reschedule,
    "pin": _cmd_pin,
    "report": _cmd_report,
    "growth": _cmd_growth,
    "verify_tool": _cmd_verify,
    "verify": _cmd_verify,
    "idea": _cmd_idea,
    "test": _cmd_test,
}


def apply_admin_command(
    action: str,
    params: dict[str, Any] | None,
    cfg: Config,
    state: StateStore,
    queue: QueueStore,
    *,
    now: datetime | None = None,
    by: str = "admin",
    dry_run: bool = False,
) -> CommandResult:
    """Apply one admin action (from the bot or a dashboard command file)."""
    clean_action = str(action or "").strip().lower()
    handler = HANDLERS.get(clean_action)
    if handler is None:
        return _fail(UNKNOWN_COMMAND_FA)
    token = _DRY_RUN.set(bool(dry_run))
    try:
        return handler(cfg, state, queue, dict(params or {}), now or utcnow(), by)
    except PlatformError as exc:  # pragma: no cover - defensive
        log.exception("Admin command %s failed", clean_action)
        return _fail(f"❌ خطای پلتفرم هنگام اجرای دستور: {escape_html(str(exc))}")
    except Exception as exc:  # noqa: BLE001 - the bot must always answer
        log.exception("Admin command %s crashed", clean_action)
        return _fail(f"❌ خطای غیرمنتظره هنگام اجرای دستور: {escape_html(str(exc)[:200])}")
    finally:
        _DRY_RUN.reset(token)
