"""Publishing pipeline: admin polling → healthcheck → due variants → state save.

One call = one GitHub Actions run (every ~15 minutes). It is safe to re-run:
state is only mutated after a send succeeded / failed in a classified way,
and every clock-dependent decision uses the same ``now``.

Failure isolation rules:
  * one platform failing never stops the others,
  * one post failing never stops the next post on that platform (except for
    auth/config errors and geo-blocks, where the platform is skipped for the
    rest of the run),
  * geo-blocked platforms automatically fall back to "assisted packs".
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from bot.admin.router import poll_admin_updates
from bot.admin.transport import build_admin_client
from bot.config import Config
from bot.errors import ConfigError, GeoBlockedError, PlatformError
from bot.models import Post, Variant
from bot.platforms import Publisher, build_publishers
from bot.platforms.assisted import create_assisted_pack
from bot.queue import QueueStore
from bot.state import StateStore
from bot.utils import ensure_aware, parse_iso, to_iso, truncate, utcnow

log = logging.getLogger(__name__)


@dataclass
class PublishSummary:
    started_at: str = ""
    dry_run: bool = False
    paused: bool = False
    published: list[dict[str, Any]] = field(default_factory=list)
    planned: list[dict[str, Any]] = field(default_factory=list)
    retried: list[dict[str, Any]] = field(default_factory=list)
    failed: list[dict[str, Any]] = field(default_factory=list)
    assisted: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    admin: dict[str, Any] = field(default_factory=dict)
    health: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def counts(self) -> dict[str, int]:
        return {
            "published": len(self.published),
            "planned": len(self.planned),
            "retried": len(self.retried),
            "failed": len(self.failed),
            "assisted": len(self.assisted),
            "skipped": len(self.skipped),
        }

    def lines(self) -> list[str]:
        """Short log-friendly lines (one per outcome)."""
        rows: list[str] = []
        for item in self.published:
            rows.append(f"[published] {item['platform']} {item['post_id']} -> {item.get('external_id', '')}")
        for item in self.planned:
            rows.append(f"[dry-run] {item['platform']} {item['post_id']} would send parts={item.get('parts')}")
        for item in self.assisted:
            rows.append(f"[assisted] {item['platform']} {item['post_id']} -> pack {item.get('pack_id')} notified={item.get('notified')}")
        for item in self.retried:
            rows.append(f"[retry] {item['platform']} {item['post_id']} attempt={item.get('attempt')} retry_at={item.get('retry_at')} error={item.get('error')}")
        for item in self.failed:
            rows.append(f"[failed] {item['platform']} {item['post_id']} kind={item.get('error_kind')} error={item.get('error')}")
        for item in self.skipped:
            rows.append(f"[skipped] {item['platform']} {item['post_id']} {item.get('reason')}")
        for name, health in self.health.items():
            rows.append(f"[health] {name} ok={health.get('ok')} status={health.get('error_kind') or 'ok'} {truncate(health.get('message', ''), 120)}")
        for error in self.errors:
            rows.append(f"[error] {error}")
        return rows


def _row(post: Post, variant: Variant) -> dict[str, Any]:
    return {
        "post_id": post.id,
        "platform": variant.platform,
        "title": truncate(post.title or post.id, 120),
        "scheduled_at": variant.scheduled_at,
    }


def _healthcheck_due(cfg: Config, state: StateStore, now: datetime) -> bool:
    last = parse_iso(state.data.get("last_healthcheck_at"))
    if last is None:
        return True
    hours = max(0.0, cfg.get_float("publish.healthcheck_every_hours", 6))
    return (ensure_aware(now) - ensure_aware(last)) >= timedelta(hours=hours)


def _run_healthchecks(cfg: Config, state: StateStore, publishers: dict[str, Publisher], summary: PublishSummary, now: datetime) -> None:
    for name, publisher in publishers.items():
        try:
            result = publisher.healthcheck()
        except Exception as exc:  # noqa: BLE001 - healthcheck must never break the run
            log.exception("Healthcheck crashed for %s", name)
            result = {"ok": False, "error_kind": "error", "message": str(exc)[:300], "latency_ms": 0, "details": {}}
        if not isinstance(result, dict):
            result = {"ok": False, "error_kind": "error", "message": "invalid healthcheck result", "latency_ms": 0, "details": {}}
        previous_status = str(state.platform_health(name).get("status") or "unknown")
        entry = state.record_health(name, result, now)
        summary.health[name] = {
            "ok": bool(entry.get("ok")),
            "error_kind": entry.get("error_kind", ""),
            "status": entry.get("status", ""),
            "message": entry.get("message", ""),
            "latency_ms": entry.get("latency_ms", 0),
        }
        if not entry.get("ok"):
            state.record_platform_event(name, entry.get("error_kind") or "error", entry.get("message") or "healthcheck failed", now)
        elif previous_status in ("geo_blocked", "error", "transient", "auth", "config") and previous_status != entry.get("status"):
            state.record_platform_event(name, "recovered", f"healthcheck ok (was {previous_status})", now)


def run_publish(
    cfg: Config,
    *,
    dry_run: bool | None = None,
    platform: str | None = None,
    limit: int | None = None,
    poll_admin: bool | None = None,
    healthcheck: bool = True,
    now: datetime | None = None,
    publishers: dict[str, Publisher] | None = None,
    admin_client: Any = None,
) -> PublishSummary:
    """Run one publish cycle. Returns a summary; never raises for platform errors."""
    now = ensure_aware(now or utcnow())
    dry_run = bool(cfg.dry_run_env() if dry_run is None else dry_run)
    summary = PublishSummary(started_at=to_iso(now), dry_run=dry_run)

    state = StateStore.load(cfg.path("state"))
    queue = QueueStore.load(cfg.path("queue"))
    state.ensure_first_run(now)
    day = cfg.local_day(now)

    # --- admin bot polling (before publishing so /pause works immediately) --
    do_poll = cfg.get_bool("publish.admin_poll", True) if poll_admin is None else bool(poll_admin)
    if admin_client is None:
        admin_client = build_admin_client(cfg, dry_run=dry_run)
    if do_poll:
        try:
            summary.admin = poll_admin_updates(cfg, state, queue, admin_client, dry_run=dry_run, now=now)
        except Exception as exc:  # noqa: BLE001 - admin bot trouble must not stop publishing
            log.exception("Admin polling crashed")
            summary.admin = {"handled": 0, "ignored": 0, "errors": [str(exc)[:200]]}
            summary.errors.append(f"admin polling crashed: {exc}")
    else:
        summary.admin = {"handled": 0, "ignored": 0, "errors": []}

    # --- platform selection / publishers ------------------------------------
    enabled = cfg.enabled_platforms()
    if platform:
        requested = str(platform).strip().lower()
        if requested not in cfg.platform_names():
            summary.errors.append(f"unknown platform '{requested}'")
            enabled = []
        elif requested not in enabled:
            summary.errors.append(f"platform '{requested}' is not enabled in config.yaml")
            enabled = []
        else:
            enabled = [requested]
    all_publishers: dict[str, Publisher] = {}
    if publishers is not None:
        all_publishers = {name: pubs for name, pubs in publishers.items() if name in cfg.enabled_platforms()}
    else:
        for name in cfg.enabled_platforms():
            try:
                all_publishers.update(build_publishers(cfg, [name], dry_run=dry_run))
            except ConfigError as exc:
                summary.errors.append(str(exc))

    # --- healthcheck (every N hours; skipped in dry-run) --------------------
    if healthcheck and not dry_run and _healthcheck_due(cfg, state, now) and all_publishers:
        selected = {name: pub for name, pub in all_publishers.items() if name in enabled}
        if selected:
            _run_healthchecks(cfg, state, selected, summary, now)
            state.data["last_healthcheck_at"] = to_iso(now)

    # --- publish loop --------------------------------------------------------
    if state.paused:
        summary.paused = True
    elif enabled:
        max_total = max(0, int(limit if limit is not None else cfg.get_int("limits.max_posts_per_run", 4)))
        max_per_platform = max(1, cfg.get_int("limits.max_posts_per_platform_per_run", 2))
        max_attempts = max(1, cfg.get_int("limits.max_send_attempts", 3))
        retry_base = max(1, cfg.get_int("limits.retry_base_minutes", 10))
        retry_max = max(retry_base, cfg.get_int("limits.retry_max_minutes", 120))
        max_late_hours = max(0.0, cfg.get_float("limits.max_late_hours", 12))
        direct_assisted = cfg.get_bool("geo_block.direct_assisted_when_marked", True)
        usage_month = ensure_aware(now).strftime("%Y-%m")
        total_done = 0

        for name in enabled:
            if total_done >= max_total:
                break
            if state.is_platform_paused(name):
                log.info("[publish] platform %s is paused; skipping", name)
                continue
            publisher = all_publishers.get(name)
            if publisher is None:
                continue
            tried = 0
            done = 0
            broken = False
            candidates = queue.queued_variants(now, name)
            for post, variant in candidates:
                if total_done >= max_total or done >= max_per_platform or tried >= max_per_platform * 2 or broken:
                    break
                item = _row(post, variant)
                scheduled = parse_iso(variant.scheduled_at)

                # Too late (e.g. long Actions outage): expire instead of posting stale news.
                if scheduled is not None and (now - scheduled) > timedelta(hours=max_late_hours):
                    reason = f"expired: scheduled {to_iso(scheduled)} is more than {max_late_hours:g}h late"
                    if not dry_run:
                        queue.skip_variant(post, variant, reason, now)
                        state.bump_daily(name, "skipped", day)
                        state.record_platform_event(name, "expired", f"{post.id}: {reason}", now)
                    summary.skipped.append({**item, "reason": reason})
                    continue

                # Dedicated rule: focus_language limits a platform (e.g. X=en).
                language = str(post.language or "").strip().lower()
                if not publisher.accepts_language(language):
                    reason = f"language '{language}' is not accepted by {name} (focus_language)"
                    if not dry_run:
                        queue.skip_variant(post, variant, reason, now)
                        state.bump_daily(name, "skipped", day)
                        state.record_platform_event(name, "skipped", f"{post.id}: {reason}", now)
                    summary.skipped.append({**item, "reason": reason})
                    continue

                # Platforms configured with mode: assisted build a manual pack
                # immediately; no network call is attempted.
                if publisher.assisted_mode():
                    reason = "platform is configured in assisted mode (manual publishing)"
                    if dry_run:
                        try:
                            plan = publisher.format(post, variant)
                            parts = [str(part.get("kind") or "") for part in plan.parts]
                            plan_warnings = list(plan.warnings)
                        except PlatformError as exc:
                            summary.errors.append(f"{name} {post.id}: assisted preview failed: {exc}")
                            continue
                        summary.planned.append({
                            **item,
                            "parts": parts,
                            "warnings": plan_warnings + ["assisted mode: manual pack will be created"],
                            "assisted": True,
                        })
                        tried += 1
                        done += 1
                        total_done += 1
                        continue
                    pack = create_assisted_pack(
                        cfg, post, variant, name, now=now, reason=reason,
                        admin_client=admin_client, notify=True,
                    )
                    queue.mark_assisted(post.id, name, pack["id"], reason, now, error_kind="assisted_mode")
                    state.bump_daily(name, "assisted", day)
                    state.bump("assisted")
                    state.record_platform_event(name, "assisted", f"{post.id}: assisted mode pack {pack['id']}", now)
                    summary.assisted.append({
                        **item, "pack_id": pack["id"], "reason": reason, "notified": bool(pack.get("notified")),
                    })
                    log.info("[publish] %s %s -> assisted pack %s (assisted mode)", name, post.id, pack["id"])
                    tried += 1
                    done += 1
                    total_done += 1
                    continue

                # Monthly API quota cap (X): when reached (or the planned
                # thread would exceed it), never call the platform; build an
                # assisted pack so the post is not lost.
                monthly_limit = int(getattr(publisher, "monthly_post_limit", 0) or 0)
                if monthly_limit > 0:
                    usage = state.platform_usage(name, usage_month)
                    used = int(usage.get("requests", 0) or 0)
                    planned_parts = 1
                    plan = None
                    if used < monthly_limit:
                        try:
                            plan = publisher.format(post, variant)
                            planned_parts = max(1, len(plan.parts))
                        except PlatformError:
                            planned_parts = 1
                    if used >= monthly_limit or used + planned_parts > monthly_limit:
                        reason = (
                            f"monthly post cap reached on {name} "
                            f"({used}+{planned_parts}/{monthly_limit} tweets this month)"
                        )
                        if dry_run:
                            try:
                                if plan is None:
                                    plan = publisher.format(post, variant)
                                parts = [str(part.get("kind") or "") for part in plan.parts]
                                plan_warnings = list(plan.warnings)
                            except PlatformError as exc:
                                summary.errors.append(f"{name} {post.id}: cap preview failed: {exc}")
                                continue
                            summary.planned.append({
                                **item,
                                "parts": parts,
                                "warnings": plan_warnings + [reason],
                                "assisted": True,
                            })
                            tried += 1
                            done += 1
                            total_done += 1
                            continue
                        pack = create_assisted_pack(
                            cfg, post, variant, name, now=now, reason=reason,
                            admin_client=admin_client, notify=True,
                        )
                        queue.mark_assisted(post.id, name, pack["id"], reason, now, error_kind="monthly_cap")
                        state.bump_daily(name, "assisted", day)
                        state.bump("assisted")
                        state.record_platform_event(name, "assisted", f"{post.id}: {reason}; pack {pack['id']}", now)
                        summary.assisted.append({
                            **item, "pack_id": pack["id"], "reason": reason, "notified": bool(pack.get("notified")),
                        })
                        log.warning("[publish] %s monthly cap reached (%s+%s/%s) -> assisted pack %s", name, used, planned_parts, monthly_limit, pack["id"])
                        tried += 1
                        done += 1
                        total_done += 1
                        continue

                # Already known to be geo-blocked: skip the network and go straight to assisted.
                if not dry_run and direct_assisted and state.is_geo_blocked(name):
                    pack = create_assisted_pack(
                        cfg, post, variant, name, now=now,
                        reason="platform is marked geo_blocked (healthcheck or earlier run)",
                        admin_client=admin_client, notify=True,
                    )
                    queue.mark_assisted(post.id, name, pack["id"], "platform marked geo_blocked", now)
                    state.bump_daily(name, "assisted", day)
                    state.bump("assisted")
                    state.record_platform_event(name, "assisted", f"{post.id}: geo-block fallback pack {pack['id']}", now)
                    summary.assisted.append({**item, "pack_id": pack["id"], "reason": "geo_blocked (marked)", "notified": bool(pack.get("notified"))})
                    tried += 1
                    done += 1
                    total_done += 1
                    continue

                tried += 1
                try:
                    result = publisher.send(post, variant)
                except GeoBlockedError as exc:
                    reason = str(exc)[:400]
                    if dry_run:
                        summary.errors.append(f"{name} {post.id}: geo-blocked (dry-run): {reason}")
                        continue
                    pack = create_assisted_pack(
                        cfg, post, variant, name, now=now, reason=reason,
                        admin_client=admin_client, notify=True,
                    )
                    queue.mark_assisted(post.id, name, pack["id"], reason, now)
                    state.record_health(name, {"ok": False, "error_kind": "geo_blocked", "message": reason, "latency_ms": 0}, now)
                    state.record_platform_event(name, "geo_blocked", f"{post.id}: {reason}", now)
                    state.bump_daily(name, "assisted", day)
                    state.bump("assisted")
                    summary.assisted.append({**item, "pack_id": pack["id"], "reason": reason, "notified": bool(pack.get("notified"))})
                    log.warning("[publish] %s geo-blocked on %s -> assisted pack %s", name, post.id, pack["id"])
                    done += 1
                    total_done += 1
                    broken = True
                    continue
                except PlatformError as exc:
                    kind = str(getattr(exc, "kind", "error") or "error")
                    retryable = bool(getattr(exc, "retryable", False))
                    if dry_run:
                        summary.errors.append(f"{name} {post.id}: {kind}: {exc}")
                        continue
                    outcome = queue.register_failure(
                        post.id, name, str(exc), kind, now,
                        retryable=retryable, max_attempts=max_attempts,
                        retry_base_minutes=retry_base, retry_max_minutes=retry_max,
                    )
                    if outcome == "retry":
                        state.record_platform_event(name, "retry", f"{post.id}: {kind}: {exc}", now)
                        summary.retried.append({**item, "error": str(exc)[:300], "error_kind": kind, "attempt": variant.attempts, "retry_at": variant.next_attempt_at})
                    else:
                        state.record_platform_event(name, "failed", f"{post.id}: {kind}: {exc}", now)
                        state.bump("failed")
                        state.bump_daily(name, "failed", day)
                        if kind in ("auth", "config"):
                            state.record_health(name, {"ok": False, "error_kind": kind, "message": str(exc)[:300], "latency_ms": 0}, now)
                            broken = True
                        summary.failed.append({**item, "error": str(exc)[:300], "error_kind": kind})
                    continue
                except Exception as exc:  # noqa: BLE001 - adapter bug must not kill other platforms
                    log.exception("[publish] unexpected error from %s adapter", name)
                    if dry_run:
                        summary.errors.append(f"{name} {post.id}: adapter crash: {exc}")
                        continue
                    outcome = queue.register_failure(
                        post.id, name, f"adapter crash: {exc}", "error", now,
                        retryable=True, max_attempts=max_attempts,
                        retry_base_minutes=retry_base, retry_max_minutes=retry_max,
                    )
                    summary.errors.append(f"{name} {post.id}: adapter crash: {exc}")
                    if outcome == "failed":
                        state.record_platform_event(name, "failed", f"{post.id}: adapter crash: {exc}", now)
                        state.bump("failed")
                        state.bump_daily(name, "failed", day)
                        summary.failed.append({**item, "error": str(exc)[:300], "error_kind": "error"})
                    else:
                        summary.retried.append({**item, "error": str(exc)[:300], "error_kind": "error", "attempt": variant.attempts, "retry_at": variant.next_attempt_at})
                    continue

                # --- success ---
                parts = list((result.meta or {}).get("parts") or [])
                warnings = list((result.meta or {}).get("warnings") or [])
                if dry_run:
                    summary.planned.append({**item, "parts": parts, "warnings": warnings})
                else:
                    queue.mark_published(post.id, name, result.external_id, now, meta=result.meta)
                    published_link = str((result.meta or {}).get("url") or getattr(variant, "published_url", "") or "")
                    state.record_published(
                        post, name, now=now, day=day,
                        link=published_link, external_id=result.external_id,
                    )
                    state.bump("published")
                    state.bump_daily(name, "published", day)
                    meta = result.meta or {}
                    parts_count = len(meta.get("parts") or []) or max(1, int(meta.get("thread_length") or 1))
                    state.record_platform_usage(
                        name, usage_month, posts=1, requests=max(1, parts_count), now=now,
                    )
                    if state.is_geo_blocked(name):
                        state.record_health(name, {"ok": True, "error_kind": "", "message": "ok"}, now)
                        state.record_platform_event(name, "recovered", "send succeeded after geo_blocked", now)
                    summary.published.append({**item, "external_id": result.external_id, "warnings": warnings})
                    log.info("[publish] %s %s -> %s", name, post.id, result.external_id)
                done += 1
                total_done += 1

    # --- persist -------------------------------------------------------------
    if not dry_run:
        state.data["last_publish_at"] = to_iso(now)
        keep_days = cfg.get_int("publish.keep_days", 14)
        queue.prune(now, keep_days=keep_days)
        state.prune(now)
        state.save()
        queue.save()
    return summary
