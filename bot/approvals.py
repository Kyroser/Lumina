"""Approval policy: should a variant wait for /ok before it is published?

content.approval.mode:
  initial  -> ask for approval for the first ``initial_days`` days (starts at
              the first automated run, or at content.approval.started_at),
              afterwards ask only when the QC score is below the threshold.
  always   -> every post waits for approval.
  off      -> never ask; publish automatically.
  auto     -> ask only when quality.score < min_quality_score.
"""

from __future__ import annotations

from datetime import datetime

from bot.config import Config
from bot.models import STATUS_AWAITING_APPROVAL, STATUS_QUEUED, Post
from bot.state import StateStore
from bot.utils import ensure_aware, parse_iso, utcnow

MODES = ("initial", "always", "off", "auto")


def approval_mode(cfg: Config) -> str:
    mode = str(cfg.get("content.approval.mode", "initial") or "initial").strip().lower()
    return mode if mode in MODES else "initial"


def _post_score(post: Post) -> float:
    try:
        return float((post.quality or {}).get("score", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def approval_required(cfg: Config, state: StateStore, post: Post, now: datetime | None = None) -> bool:
    mode = approval_mode(cfg)
    if mode == "off":
        return False
    if mode == "always":
        return True
    now = ensure_aware(now or utcnow())
    threshold = cfg.get_float("content.approval.min_quality_score", 7.5)
    if mode == "auto":
        return _post_score(post) < threshold
    # mode == "initial"
    started = parse_iso(cfg.get("content.approval.started_at")) or parse_iso(state.data.get("first_run_at")) or now
    elapsed_days = (now - ensure_aware(started)).total_seconds() / 86400.0
    if elapsed_days < cfg.get_float("content.approval.initial_days", 14):
        return True
    return _post_score(post) < threshold


def initial_variant_status(cfg: Config, state: StateStore, post: Post, now: datetime | None = None) -> str:
    """Status a freshly queued variant should get."""
    return STATUS_AWAITING_APPROVAL if approval_required(cfg, state, post, now) else STATUS_QUEUED


def approval_mode_summary(cfg: Config, state: StateStore, now: datetime | None = None) -> str:
    """Short Persian description for /status and the dashboard."""
    mode = approval_mode(cfg)
    if mode == "off":
        return "خاموش (انتشار خودکار)"
    if mode == "always":
        return "همیشه دستی"
    threshold = cfg.get_float("content.approval.min_quality_score", 7.5)
    if mode == "auto":
        return f"خودکار (کیفیت زیر {threshold:g} نیاز به تأیید دارد)"
    now = ensure_aware(now or utcnow())
    started = parse_iso(cfg.get("content.approval.started_at")) or parse_iso(state.data.get("first_run_at")) or now
    elapsed = (now - ensure_aware(started)).total_seconds() / 86400.0
    days = cfg.get_float("content.approval.initial_days", 14)
    remaining = max(0.0, days - elapsed)
    if remaining > 0:
        return f"روزهای اولیه؛ {remaining:.1f} روز تا تأیید خودکار"
    return f"خودکار (کیفیت زیر {threshold:g} نیاز به تأیید دارد)"
