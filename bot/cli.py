"""Command line interface: ``python -m bot <command>``.

Commands (see README.md / GUIDE.md):
  validate [--offline]
  publish [--dry-run] [--limit N] [--platform NAME] [--no-admin] [--no-healthcheck]
  commands process [--dry-run]
  admin poll
  queue list [--all]
  enqueue FILE [--dry-run]
  platforms healthcheck [--json]
  content run [--dry-run] [--language LANG] [--limit N] [--no-media]
  collect [--dry-run] [--feed NAME] [--limit N] [--json]
  angles list [--language LANG] [--json]
  reports generate [--kind daily|weekly] [--day YYYY-MM-DD] [--force] [--dry-run] [--json]
  reports due [--dry-run] [--notify] [--json]
  reports list [--limit N] [--json]
  reports show [--kind daily|weekly] [--json]
  reports growth PLATFORM MEMBERS [--day YYYY-MM-DD] [--dry-run] [--json]
  dashboard export [--out docs] [--static-only]
  alert TEXT
"""

from __future__ import annotations

import argparse
import json
import sys
import textwrap
from pathlib import Path
from typing import Any

from bot import __version__
from bot.approvals import initial_variant_status
from bot.config import Config, load_config
from bot.errors import BotError, ConfigError
from bot.logging_setup import setup_logging
from bot.models import Post, Variant, new_post_id, text_to_blocks
from bot.queue import QueueStore
from bot.scheduling import format_local_short, parse_local_datetime
from bot.state import StateStore
from bot.utils import parse_iso, to_iso, truncate, utcnow

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _load_cfg(args: argparse.Namespace) -> Config:
    return load_config(getattr(args, "config", None))


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _load_yaml_file(path: Path) -> Any:
    import yaml

    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _load_stores(cfg: Config) -> tuple[StateStore, QueueStore]:
    return StateStore.load(cfg.path("state")), QueueStore.load(cfg.path("queue"))


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------
def cmd_validate(args: argparse.Namespace) -> int:
    from bot.admin.transport import admin_transport_summary
    from bot.platforms import PUBLISHERS, build_publishers
    from bot.tools_kb import ToolsKB

    errors: list[str] = []
    warnings: list[str] = []

    try:
        cfg = _load_cfg(args)
    except BotError as exc:
        print(f"❌ config.yaml: {exc}")
        return 1

    print(f"Lumina {__version__} — configuration check ({'offline' if args.offline else 'with healthchecks'})")
    print(f"  project: {cfg.name} | timezone: {cfg.timezone_name} | dry-run env: {cfg.dry_run_env()}")

    # --- data files --------------------------------------------------------
    for name, filename, kind in (
        ("brand", "brand", "yaml"),
        ("cta", "cta", "yaml"),
        ("tools", "tools", "json"),
        ("angles", "angles", "json"),
        ("banned_phrases", "banned_phrases", "json"),
        ("persona", "persona", "text"),
    ):
        path = cfg.path(name)
        if not path.exists():
            warnings.append(f"data file missing: {path.relative_to(cfg.root) if path.is_relative_to(cfg.root) else path}")
            continue
        try:
            if kind == "text":
                text_value = path.read_text(encoding="utf-8")
                if not text_value.strip():
                    errors.append(f"{path.name}: file is empty")
            elif kind == "yaml":
                data = _load_yaml_file(path)
                if not isinstance(data, dict):
                    errors.append(f"{path.name}: top level must be a mapping")
                elif name == "brand":
                    for key in ("name", "colors", "fonts"):
                        if key not in data:
                            warnings.append(f"brand.yaml is missing '{key}' (brand cards will use defaults)")
            else:
                data = json.loads(path.read_text(encoding="utf-8"))
                if name == "banned_phrases":
                    rules = data.get("rules") if isinstance(data, dict) else data
                    if not isinstance(rules, list) or not rules:
                        errors.append("banned_phrases.json: expected a non-empty 'rules' list")
                    else:
                        bad_rules = [item for item in rules if not isinstance(item, dict) or not (item.get("phrase") or item.get("pattern"))]
                        if bad_rules:
                            errors.append(f"banned_phrases.json: {len(bad_rules)} rules have neither phrase nor pattern")
                elif name == "tools":
                    tools = data.get("tools") if isinstance(data, dict) else None
                    if not isinstance(tools, list):
                        errors.append("tools.json: 'tools' must be a list")
                    else:
                        bad = [item for item in tools if not isinstance(item, dict) or not item.get("id")]
                        if bad:
                            errors.append(f"tools.json: {len(bad)} entries have no id")
                elif name == "angles":
                    angles = data.get("angles") if isinstance(data, dict) else data
                    if not isinstance(angles, list) or not angles:
                        errors.append("angles.json: expected a non-empty 'angles' list")
        except Exception as exc:  # noqa: BLE001 - report any parse error clearly
            errors.append(f"{path.name}: could not parse ({type(exc).__name__}: {truncate(str(exc), 120)})")

    for name in ("state", "queue"):
        path = cfg.path(name)
        if not path.exists():
            warnings.append(f"{path.name} does not exist yet; it will be created on the first publish run")
            continue
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            errors.append(f"{path.name}: invalid JSON ({truncate(str(exc), 120)})")

    # --- platforms ---------------------------------------------------------
    print("\nPlatforms:")
    enabled = cfg.enabled_platforms()
    publishers: dict[str, Any] = {}
    for name in cfg.platform_names():
        is_enabled = name in enabled
        pc = cfg.platform_cfg(name)
        if name not in PUBLISHERS:
            note = "unknown adapter (not available)"
            state_text = "ENABLED (adapter missing)" if is_enabled else "disabled"
            print(f"  - {name:<10} {state_text:<26} {note}")
            if is_enabled:
                warnings.append(f"platform '{name}' is enabled in config.yaml but its adapter is not available")
            continue
        if not is_enabled:
            print(f"  - {name:<10} disabled")
            continue
        try:
            built = build_publishers(cfg, [name])
        except ConfigError as exc:
            errors.append(str(exc))
            continue
        publisher = built.get(name)
        if publisher is None:
            continue
        publishers[name] = publisher
        if publisher.assisted_mode():
            print(f"  - {name:<10} ENABLED  assisted mode (manual pack; no token / API call)")
        else:
            token_env = str(pc.get("token_env") or "")
            token_ok = "token ✓" if cfg.secret(token_env) else f"token ✗ ({token_env})"
            if name in ("telegram", "bale", "eitaa", "rubika"):
                channel = str(pc.get("channel_id") or "").strip()
                channel_text = "channel ✓" if channel else "channel ✗ (channel_id empty)"
                print(f"  - {name:<10} ENABLED  {token_ok} | {channel_text}")
            else:
                print(f"  - {name:<10} ENABLED  {token_ok}")
        for problem in publisher.validate():
            errors.append(f"[{name}] {problem}")
        health = pc.get("geo_block") or {}
        if isinstance(health, dict) and health.get("enabled"):
            print(f"      geo-block heuristics: on (connection_errors_are_geo={bool(health.get('connection_errors_are_geo'))})")

    # --- admin bot ---------------------------------------------------------
    admin = admin_transport_summary(cfg)
    print("\nAdmin chat:")
    print(f"  transport: {admin['transport']} | base_url: {admin['base_url']}")
    print(f"  token ({admin['token_env']}): {'✓' if admin['token_configured'] else '✗ not set'}")
    print(f"  chat id: {'✓' if admin['chat_id_configured'] else '✗ not set'}")
    if not admin["token_configured"] or not admin["chat_id_configured"]:
        warnings.append("admin bot is not fully configured (publishing still works; admin commands / assisted packs need it)")

    # --- Part 2: writer / sources / media --------------------------------
    from bot.content import load_angles
    from bot.llm import LLMService
    from bot.media import load_brand, selected_font

    print("\nWriter / sources / media:")
    angles = load_angles(cfg)
    fa_count = sum(1 for angle in angles if angle.lang == "fa")
    en_count = sum(1 for angle in angles if angle.lang == "en")
    print(f"  angles: {len(angles)} total ({fa_count} fa, {en_count} en)")
    state = StateStore.load(cfg.path("state"))
    try:
        llm_rows = LLMService(cfg, state, dry_run=True).provider_status()
    except Exception as exc:  # noqa: BLE001 - validate should report, not crash
        llm_rows = []
        warnings.append(f"llm configuration could not be read: {truncate(str(exc), 140)}")
    if not llm_rows:
        warnings.append("no LLM providers configured (llm.providers in config.yaml) — `content run` live generation will fail")
    for row in llm_rows:
        token_note = "token ✓" if row["token_configured"] else f"token ✗ ({row['token_env'] or 'unset'})"
        limit_note = f"limit {row['daily_limit']}/day, used {row['used_today']}" if row["daily_limit"] else "no daily_limit set"
        enabled_note = "enabled" if row["enabled"] else "disabled"
        print(f"  - {row['name']:<10} {enabled_note:<8} model={row['model'] or '?'} | {token_note} | {limit_note}")
    if llm_rows and not any(row["token_configured"] for row in llm_rows if row["enabled"]):
        warnings.append("no enabled LLM provider has its token set (GEMINI_API_KEY / GROQ_API_KEY) — live generation needs at least one")

    feeds = [item for item in cfg.get_list("sources.feeds", []) if isinstance(item, dict)]
    enabled_feeds = [item for item in feeds if item.get("enabled", True) and item.get("name")]
    sources_enabled = cfg.get_bool("sources.enabled", False)
    print(f"  sources: {'enabled' if sources_enabled else 'disabled'} | {len(enabled_feeds)} enabled feed(s) of {len(feeds)}")
    if sources_enabled and not enabled_feeds:
        warnings.append("sources.enabled is true but no enabled feeds are configured")

    fonts_dir = cfg.path("media") / "fonts"
    brand = load_brand(cfg)
    fa_font = selected_font(cfg, brand, "fa")["regular"]
    en_font = selected_font(cfg, brand, "en")["regular"]
    if fa_font is None and en_font is None:
        warnings.append("no brand font files found in media/fonts (cards fall back to system fonts; see data/brand.yaml)")
    elif fa_font is None or en_font is None:
        missing = "fa" if fa_font is None else "en"
        warnings.append(f"brand font for '{missing}' is missing (that language falls back to system fonts)")

    for module_name, label, hint in (
        ("playwright", "Playwright (brand card rendering)", "optional: pip install -r requirements-content.txt && python -m playwright install chromium"),
        ("feedparser", "feedparser (RSS/Atom feeds)", "optional: pip install -r requirements-content.txt; the built-in XML parser works without it"),
    ):
        try:
            __import__(module_name)
        except Exception:  # noqa: BLE001
            warnings.append(f"{label} is not installed — {hint}")
    if sources_enabled and cfg.get_bool("sources.extract_full_text", False):
        try:
            __import__("trafilatura")
        except Exception:  # noqa: BLE001
            warnings.append("sources.extract_full_text is true but trafilatura is not installed — full-text extraction will be skipped")

    # --- healthchecks ------------------------------------------------------
    if not args.offline:
        print("\nHealthchecks:")
        if not publishers:
            print("  (no enabled platform with an available adapter)")
        for name, publisher in publishers.items():
            if cfg.dry_run_env():
                print(f"  - {name}: skipped (DRY_RUN is set)")
                continue
            result = publisher.healthcheck()
            status = "ok" if result.get("ok") else f"FAILED ({result.get('error_kind')})"
            print(f"  - {name}: {status} — {truncate(result.get('message') or '', 140)}")
            if not result.get("ok"):
                errors.append(f"[{name}] healthcheck: {result.get('error_kind')}: {truncate(result.get('message') or '', 160)}")

    # --- summary -----------------------------------------------------------
    if warnings:
        print("\nWarnings:")
        for item in warnings:
            print(f"  ⚠ {item}")
    if errors:
        print("\nErrors:")
        for item in errors:
            print(f"  ❌ {item}")
        print(f"\nResult: {len(errors)} error(s), {len(warnings)} warning(s)")
        return 1
    print(f"\nResult: OK ({len(warnings)} warning(s))")
    return 0


# ---------------------------------------------------------------------------
# publish
# ---------------------------------------------------------------------------
def cmd_publish(args: argparse.Namespace) -> int:
    from bot.publish import run_publish

    cfg = _load_cfg(args)
    summary = run_publish(
        cfg,
        dry_run=True if args.dry_run else None,
        platform=args.platform,
        limit=args.limit,
        poll_admin=not args.no_admin,
        healthcheck=not args.no_healthcheck,
    )
    mode = "DRY-RUN (nothing was saved)" if summary.dry_run else "LIVE"
    print(f"publish [{mode}] — {summary.started_at}")
    if summary.paused:
        print("  global pause is active: publishing skipped (admin polling and healthchecks still ran)")
    for line in summary.lines():
        print("  " + line)
    counts = summary.counts()
    print("  summary: " + ", ".join(f"{key}={value}" for key, value in counts.items()))
    if summary.admin:
        print("  admin: " + json.dumps(summary.admin, ensure_ascii=False))
    return 0


# ---------------------------------------------------------------------------
# commands process
# ---------------------------------------------------------------------------
def cmd_commands_process(args: argparse.Namespace) -> int:
    from bot.commands.processor import process_commands

    cfg = _load_cfg(args)
    state, queue = _load_stores(cfg)
    dry_run = bool(args.dry_run or cfg.dry_run_env())
    results = process_commands(cfg, state, queue, dry_run=dry_run)
    if not results:
        print("No pending command files.")
        return 0
    print(f"{'DRY-RUN — ' if dry_run else ''}Processed {len(results)} command file(s):")
    for item in results:
        mark = "✅" if item.ok else "❌"
        print(f"  {mark} {item.file}: {item.action} -> {truncate(item.message, 140)}")
    if not dry_run:
        state.save()
        queue.save()
    return 0


# ---------------------------------------------------------------------------
# admin poll
# ---------------------------------------------------------------------------
def cmd_admin_poll(args: argparse.Namespace) -> int:
    from bot.admin.router import poll_admin_updates
    from bot.admin.transport import build_admin_client

    cfg = _load_cfg(args)
    state, queue = _load_stores(cfg)
    dry_run = bool(cfg.dry_run_env())
    client = build_admin_client(cfg, dry_run=dry_run)
    if client is None:
        print("Admin bot token is not set; nothing to poll.")
        return 0
    info = poll_admin_updates(cfg, state, queue, client, now=utcnow(), dry_run=dry_run)
    if not dry_run:
        state.save()
        queue.save()
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


# ---------------------------------------------------------------------------
# queue list
# ---------------------------------------------------------------------------
def cmd_queue_list(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args)
    _, queue = _load_stores(cfg)
    posts = queue.posts if args.all else queue.live()
    if not posts:
        print("Queue is empty." + ("" if args.all else " (use --all to include finished posts)"))
        return 0

    rows: list[tuple[str, str, int, str]] = []
    for post in posts:
        for variant in post.variants.values():
            if not args.all and not variant.is_live:
                continue
            lines = [
                f"{variant.platform:<10} {variant.status:<18} {format_local_short(cfg, variant.scheduled_at):<12}",
                post.id,
                truncate(post.title or "(untitled)", 64),
            ]
            if variant.status == "assisted":
                lines.append(f"pack={variant.assisted_pack_id or '—'}")
            if variant.last_error and variant.status in ("failed", "assisted", "queued", "needs_image"):
                lines.append(f"err={truncate(variant.last_error, 60)}")
            rows.append((variant.scheduled_at or "9999", " | ".join(lines), int(post.priority or 0), variant.status))
    if not rows:
        print("No live queue items. Use --all to include finished posts.")
        return 0
    rows.sort(key=lambda row: (row[0], row[1]))
    for _, line, priority, _ in rows:
        print(("📌 " if priority >= 100 else "   ") + line)
    return 0


# ---------------------------------------------------------------------------
# enqueue
# ---------------------------------------------------------------------------
def _parse_schedule(cfg: Config, raw: Any, fallback: datetime) -> str:
    if raw is None or str(raw).strip() == "":
        return to_iso(fallback)
    text = str(raw).strip()
    stamp = None
    if "T" in text or text.endswith("Z") or "+" in text:
        stamp = parse_iso(text)
    if stamp is None:
        stamp = parse_local_datetime(cfg, text)
    if stamp is None:
        raise ConfigError(f"invalid scheduled_at value: {raw!r} (use ISO-8601 or 'YYYY-MM-DD HH:MM' Tehran time)")
    return to_iso(stamp)


def _post_from_file(cfg: Config, path: Path, now: datetime) -> Post:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"could not read {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("the enqueue file must contain one JSON object describing a post")

    data = dict(raw)
    # Tolerate a few friendly aliases from hand-written files.
    if "body_blocks" not in data and data.get("body"):
        data["body_blocks"] = text_to_blocks(str(data["body"]))
    if "body_blocks" not in data and data.get("text"):
        data["body_blocks"] = text_to_blocks(str(data["text"]))
    if isinstance(data.get("hashtags"), str):
        data["hashtags"] = [tag for tag in data["hashtags"].split() if tag.startswith("#")]
    if isinstance(data.get("entities"), str):
        data["entities"] = [data["entities"]]
    allowed = {
        "id", "language", "type", "angle", "entities", "title", "body_blocks", "facts", "media",
        "hashtags", "cta", "source", "sources", "quality", "priority", "breaking", "editorial_note",
    }
    clean = {key: data[key] for key in allowed if key in data}
    clean["id"] = str(clean.get("id") or "").strip() or new_post_id(now)
    if not isinstance(clean.get("body_blocks"), list) or not clean["body_blocks"]:
        raise ConfigError("the post has no body: provide 'body_blocks' or 'body'")
    if not str(clean.get("title") or "").strip():
        raise ConfigError("the post has no 'title'")
    clean["origin"] = "enqueue"
    clean["created_at"] = to_iso(now)
    clean["updated_at"] = to_iso(now)
    return Post.from_dict(clean)


def cmd_enqueue(args: argparse.Namespace) -> int:
    from bot.platforms import PUBLISHERS
    from bot.platforms.rules import platform_accepts_language

    cfg = _load_cfg(args)
    now = utcnow()
    path = Path(args.file)
    post = _post_from_file(cfg, path, now)
    state, queue = _load_stores(cfg)
    dry_run = bool(args.dry_run or cfg.dry_run_env())

    if queue.find(post.id) is not None and any(existing.id == post.id for existing in queue.posts):
        print(f"❌ a post with id {post.id} already exists in the queue")
        return 1

    raw = json.loads(path.read_text(encoding="utf-8"))
    requested = raw.get("platforms") if isinstance(raw.get("platforms"), list) else None
    targets = [str(name).strip().lower() for name in (requested or cfg.enabled_platforms()) if str(name).strip()]
    if not targets:
        print("❌ no target platforms: enable platforms in config.yaml or add a 'platforms' list to the file")
        return 1

    skipped: list[str] = []
    for name in targets:
        if name not in cfg.platform_names():
            print(f"❌ unknown platform '{name}'")
            return 1
        if name not in PUBLISHERS:
            skipped.append(name)
            continue
        if not platform_accepts_language(cfg, name, post.language):
            skipped.append(f"{name} (focus_language does not accept {post.language})")
            continue
        status = initial_variant_status(cfg, state, post, now)
        post.variants[name] = Variant(
            platform=name,
            status=status,
            scheduled_at=_parse_schedule(cfg, raw.get("scheduled_at"), now),
        )
    if skipped:
        print("⚠ skipped platforms: " + ", ".join(skipped))
    if not post.variants:
        print("❌ none of the target platforms can accept this post (available: " + ", ".join(sorted(PUBLISHERS)) + ")")
        return 1

    print(f"{'DRY-RUN — ' if dry_run else ''}post {post.id}: {truncate(post.title, 70)}")
    for name, variant in post.variants.items():
        print(f"  {name:<10} status={variant.status:<18} scheduled={format_local_short(cfg, variant.scheduled_at)} (Tehran)")
    if dry_run:
        print("  nothing was saved (remove --dry-run to enqueue)")
        return 0
    state.ensure_first_run(now)
    queue.add(post)
    queue.save()
    state.save()
    print("  saved to data/queue.json")
    return 0


# ---------------------------------------------------------------------------
# platforms healthcheck
# ---------------------------------------------------------------------------
def cmd_platforms_healthcheck(args: argparse.Namespace) -> int:
    from bot.platforms import PUBLISHERS, build_publishers

    cfg = _load_cfg(args)
    state, _ = _load_stores(cfg)
    dry_run = bool(cfg.dry_run_env())
    now = utcnow()
    results: dict[str, Any] = {}
    for name in cfg.enabled_platforms():
        if name not in PUBLISHERS:
            results[name] = {"ok": False, "error_kind": "config", "message": "unknown platform adapter", "latency_ms": 0, "details": {}}
            continue
        try:
            publisher = build_publishers(cfg, [name], dry_run=dry_run).get(name)
            if publisher is None:
                continue
            result = publisher.healthcheck()
        except Exception as exc:  # noqa: BLE001 - healthcheck command must not crash
            result = {"ok": False, "error_kind": "error", "message": str(exc)[:300], "latency_ms": 0, "details": {}}
        results[name] = result
        if not dry_run:
            state.record_health(name, result, now)
    if not dry_run:
        state.save()
    if args.json:
        _print_json(results)
        return 0
    if not results:
        print("No enabled platforms.")
        return 0
    for name, result in results.items():
        status = "✅ ok" if result.get("ok") else f"❌ {result.get('error_kind', 'error')}"
        print(f"{name:<10} {status:<20} {result.get('latency_ms', 0)}ms  {truncate(result.get('message') or '', 140)}")
    return 0


# ---------------------------------------------------------------------------
# content pipeline (Part 2)
# ---------------------------------------------------------------------------
def cmd_content_run(args: argparse.Namespace) -> int:
    from bot.content import run_content_pipeline

    cfg = _load_cfg(args)
    dry_run = bool(args.dry_run or cfg.dry_run_env())
    languages: list[str] = []
    for raw in args.language or []:
        languages.extend(part.strip().lower() for part in str(raw).split(",") if part.strip())
    summary = run_content_pipeline(
        cfg,
        dry_run=dry_run,
        languages=languages or None,
        limit=args.limit,
        no_media=bool(args.no_media),
    )
    exit_code = 1 if (summary.errors and not summary.generated and not dry_run) else 0
    if args.json:
        _print_json(summary.as_dict())
        return exit_code
    print(f"{'DRY-RUN — ' if dry_run else ''}Lumina content run {summary.day} (Tehran)")
    collection = summary.collection or {}
    if collection.get("skipped"):
        print("  sources: skipped")
    elif collection:
        print(
            f"  sources: {collection.get('ok', 0)}/{collection.get('feeds', 0)} ok "
            f"(failed={collection.get('failed', 0)}, blocked={collection.get('blocked', 0)}, "
            f"items={collection.get('items', 0)}, new={collection.get('new_items', 0)})"
        )
    for line in summary.lines():
        print(f"  {line}")
    if summary.skipped_reason:
        print(f"  skipped: {summary.skipped_reason}")
    counts = summary.counts()
    print(
        f"Result: generated={counts['generated']} rejected={counts['rejected']} "
        f"errors={counts['errors']} warnings={counts['warnings']}"
    )
    if dry_run:
        print("  dry-run: nothing was saved" + (" (offline drafts, no LLM call)" if counts["generated"] else ""))
    return exit_code


def cmd_collect(args: argparse.Namespace) -> int:
    from bot.content import run_collect

    cfg = _load_cfg(args)
    dry_run = bool(args.dry_run or cfg.dry_run_env())
    summary = run_collect(cfg, dry_run=dry_run, feed_names=args.feed or None, limit=args.limit)
    if args.json:
        _print_json({
            "started_at": summary.started_at,
            "day": summary.day,
            "dry_run": dry_run,
            "skipped": summary.skipped,
            "counts": summary.counts(),
            "results": summary.results,
            "errors": summary.errors,
            "items": [
                {
                    "id": item.id, "source": item.source, "title": item.title, "url": item.url,
                    "language": item.language, "published_at": item.published_at,
                }
                for item in summary.items
            ],
        })
        return 0
    print(f"{'DRY-RUN — ' if dry_run else ''}Lumina source collection {summary.day}")
    if summary.skipped:
        if dry_run and summary.results:
            print("  skipped (dry-run: no network calls; source health not saved)")
        else:
            print("  skipped (sources disabled or no enabled feeds)")
    for row in summary.lines():
        print(f"  {row}")
    for error in summary.errors:
        print(f"  ⚠ {error}")
    counts = summary.counts()
    print(
        f"Result: ok={counts['ok']}/{counts['feeds']} failed={counts['failed']} blocked={counts['blocked']} "
        f"items={counts['items']} new={counts['new_items']}"
    )
    if dry_run:
        print("  dry-run: source health was not saved")
    return 0


def cmd_angles_list(args: argparse.Namespace) -> int:
    from bot.content import load_angles

    cfg = _load_cfg(args)
    angles = load_angles(cfg)
    language = str(args.language or "").strip().lower()
    if language:
        angles = [angle for angle in angles if angle.lang == language]
    if args.json:
        _print_json([angle.to_dict() for angle in angles])
        return 0
    print(f"{len(angles)} editorial angle(s)" + (f" for language '{language}'" if language else ""))
    for angle in angles:
        source_mark = "needs-source" if angle.needs_source else "evergreen"
        print(f"  {angle.id:<35} {angle.lang:<2} {angle.type_hint:<12} {angle.media_hint:<12} {source_mark:<12} {truncate(angle.label, 60)}")
    return 0


# ---------------------------------------------------------------------------
# reports (Part 4)
# ---------------------------------------------------------------------------
def cmd_reports_generate(args: argparse.Namespace) -> int:
    from bot.reports import generate_report

    cfg = _load_cfg(args)
    state, queue = _load_stores(cfg)
    dry_run = bool(args.dry_run or cfg.dry_run_env())
    directory = cfg.path("reports_dir")
    before = {path.name for path in directory.glob("*.json")} if directory.exists() else set()
    report = generate_report(
        cfg, state, kind=args.kind, day=args.day, queue=queue, now=utcnow(),
        write=not dry_run, force=bool(args.force),
    )
    if not dry_run:
        state.save()
    written = (not dry_run) and (bool(args.force) or report["file"] not in before)
    path = directory / report["file"]
    if args.json:
        _print_json({"dry_run": dry_run, "written": written, "file": str(path), "report": report})
        return 0
    print(report["summary"])
    if dry_run:
        print("dry-run: no report file or state was written")
    else:
        note = "saved" if written else "already existed (use --force to overwrite)"
        print(f"report file: {path} ({note})")
    return 0


def cmd_reports_due(args: argparse.Namespace) -> int:
    from bot.admin.transport import build_admin_client, send_admin_text
    from bot.reports import run_due_reports

    cfg = _load_cfg(args)
    state, queue = _load_stores(cfg)
    dry_run = bool(args.dry_run or cfg.dry_run_env())
    results = run_due_reports(cfg, state, queue=queue, now=utcnow(), dry_run=dry_run, force=bool(getattr(args, "force", False)))
    if not dry_run and results:
        state.save()
    notified = 0
    notify_errors: list[str] = []
    if args.notify and not dry_run and results:
        client = build_admin_client(cfg, dry_run=False)
        if client is None or not cfg.admin_chat_id():
            notify_errors.append("admin bot token / chat id is not configured")
        else:
            for entry in results:
                if send_admin_text(cfg, client, entry["report"].get("summary", ""), plain=True):
                    notified += 1
                else:
                    notify_errors.append(f"could not send {entry['kind']} report to the admin chat")
    if args.json:
        _print_json({
            "dry_run": dry_run,
            "generated": [
                {
                    "kind": entry["kind"],
                    "file": entry["file"],
                    "written": bool(entry["written"]),
                    "report": entry["report"],
                }
                for entry in results
            ],
            "notified": notified,
            "notify_errors": notify_errors,
        })
        return 0
    if not results:
        print("No reports are due." + (" (dry-run)" if dry_run else ""))
        return 0
    for entry in results:
        print(entry["report"]["summary"])
        print(f"  file: {cfg.path('reports_dir') / entry['file']} ({'written' if entry['written'] else 'already existed'})")
    if dry_run:
        print("dry-run: nothing was saved")
    elif args.notify:
        if notify_errors:
            print("notify skipped: " + "; ".join(notify_errors))
        else:
            print(f"admin notified for {notified} report(s)")
    return 0


def cmd_reports_list(args: argparse.Namespace) -> int:
    from bot.reports import load_reports

    cfg = _load_cfg(args)
    reports = load_reports(cfg, limit=args.limit)
    if args.json:
        _print_json(reports)
        return 0
    if not reports:
        print("No stored reports yet. Run `python -m bot reports generate`.")
        return 0
    for report in reports:
        metrics = report.get("metrics") if isinstance(report.get("metrics"), dict) else {}
        print(
            f"{str(report.get('file') or ''):<26} {str(report.get('kind') or 'daily'):<7} "
            f"{str(report.get('period_start') or report.get('date') or '')}..{str(report.get('period_end') or report.get('date') or '')} "
            f"published={metrics.get('published', 0)} failed={metrics.get('failed', 0)} "
            f"assisted={metrics.get('assisted', 0)} generated={metrics.get('generated', 0)}"
        )
    return 0


def cmd_reports_show(args: argparse.Namespace) -> int:
    from bot.reports import REPORT_KINDS, latest_report

    cfg = _load_cfg(args)
    kind = str(args.kind or "").strip().lower() or None
    if kind and kind not in REPORT_KINDS:
        raise ConfigError("report kind must be daily or weekly")
    report = latest_report(cfg, kind=kind)
    if args.json:
        _print_json(report)
        return 0
    if not report:
        print("No stored report found.")
        return 0
    print(report.get("summary") or "")
    print(f"  file: {cfg.path('reports_dir') / str(report.get('file') or '')}")
    return 0


def cmd_reports_growth(args: argparse.Namespace) -> int:
    from bot.reports import parse_day

    cfg = _load_cfg(args)
    state, _ = _load_stores(cfg)
    dry_run = bool(args.dry_run or cfg.dry_run_env())
    platform = str(args.platform or "").strip().lower()
    if platform not in cfg.platform_names():
        raise ConfigError(f"unknown platform {platform!r}; valid: {', '.join(cfg.platform_names())}")
    try:
        members = int(args.members)
    except (TypeError, ValueError) as exc:
        raise ConfigError("members must be an integer") from exc
    if members < 0:
        raise ConfigError("members must be zero or positive")
    now = utcnow()
    day = str(args.day).strip() if args.day else cfg.local_day(now)
    parse_day(day)
    growth = state.data.get("growth") if isinstance(state.data.get("growth"), dict) else {}
    previous: int | None = None
    previous_day: str | None = None
    for old_day in sorted(growth):
        bucket = growth.get(old_day)
        if old_day < day and isinstance(bucket, dict) and platform in bucket:
            try:
                previous = int(bucket[platform])
                previous_day = old_day
            except (TypeError, ValueError):
                continue
    if not dry_run:
        state.record_growth(day, platform, members)
        state.save()
    delta = None if previous is None else members - previous
    result = {
        "dry_run": dry_run, "platform": platform, "day": day, "members": members,
        "previous": previous, "previous_day": previous_day, "delta": delta,
    }
    if args.json:
        _print_json(result)
        return 0
    text = f"📈 رشد {platform}: {members} عضو در {day}"
    if previous is not None:
        text += f" (قبلی {previous} در {previous_day}، تغییر {delta:+d})"
    else:
        text += " (اولین ثبت)"
    print(text + (" — dry-run: nothing saved" if dry_run else ""))
    return 0


# ---------------------------------------------------------------------------
# dashboard export
# ---------------------------------------------------------------------------
def cmd_dashboard_export(args: argparse.Namespace) -> int:
    from bot.dashboard import export_dashboard

    cfg = _load_cfg(args)
    result = export_dashboard(cfg, args.out, static_only=args.static_only, passphrase=args.passphrase)
    mode = "static files only" if result["static_only"] else f"static files + encrypted bundle ({result.get('bundle_bytes', 0)} bytes)"
    print(f"Dashboard exported to {result['out']} ({mode})")
    print(f"  repo={result['repo'] or '(not set yet — set dashboard.repo or GITHUB_REPOSITORY)'} branch={result['branch']}")
    if not result["static_only"]:
        print(f"  bundle: {result['bundle']} | posts: {result['posts']} | pbkdf2 iterations: {result['iterations']}")
    return 0


# ---------------------------------------------------------------------------
# alert
# ---------------------------------------------------------------------------
def cmd_alert(args: argparse.Namespace) -> int:
    from bot.admin.transport import build_admin_client, send_admin_text

    try:
        cfg = _load_cfg(args)
    except BotError as exc:
        print(f"alert skipped (config error): {exc}", file=sys.stderr)
        return 0
    client = build_admin_client(cfg, dry_run=False)
    if client is None or not cfg.admin_chat_id():
        print("alert skipped (admin bot token / chat id not configured)")
        return 0
    text = "🚨 هشدار Lumina\n" + str(args.text or "").strip()
    ok = send_admin_text(cfg, client, text, plain=True)
    print("alert sent" if ok else "alert could not be sent (see logs)")
    return 0


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m bot",
        description="Lumina: multi-platform AI & tech media bot.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent(
            """\
            examples:
              python -m bot validate --offline
              python -m bot publish --dry-run
              python -m bot enqueue data/samples/sample_post.json
              python -m bot content run --dry-run
              python -m bot collect --dry-run
              python -m bot angles list --language fa
              python -m bot reports due --dry-run
              python -m bot reports generate --kind daily --day 2026-12-17
              python -m bot reports growth telegram 120
              python -m bot commands process
              python -m bot admin poll
              python -m bot dashboard export --out docs
            """
        ),
    )
    parser.add_argument("--version", action="version", version=f"Lumina {__version__}")
    parser.add_argument("--config", default=None, help="path to config.yaml (default: <project root>/config.yaml)")
    sub = parser.add_subparsers(dest="command", required=True)

    # validate
    p = sub.add_parser("validate", help="check configuration, data files and platform credentials")
    p.add_argument("--offline", action="store_true", help="do not call any platform API (no healthchecks)")
    p.set_defaults(func=cmd_validate)

    # publish
    p = sub.add_parser("publish", help="run one publish cycle (admin poll + healthcheck + due posts)")
    p.add_argument("--dry-run", action="store_true", help="build/send plan only; never save state or post anything")
    p.add_argument("--limit", type=int, default=None, help="max posts to send in this run (default: limits.max_posts_per_run)")
    p.add_argument("--platform", default=None, help="only this platform (e.g. telegram)")
    p.add_argument("--no-admin", action="store_true", help="do not poll admin bot updates in this run")
    p.add_argument("--no-healthcheck", action="store_true", help="do not run platform healthchecks in this run")
    p.set_defaults(func=cmd_publish)

    # commands
    p = sub.add_parser("commands", help="dashboard command files")
    sub_c = p.add_subparsers(dest="commands_command", required=True)
    pc = sub_c.add_parser("process", help="process pending data/commands/*.json files")
    pc.add_argument("--dry-run", action="store_true", help="validate and report only; keep the files")
    pc.set_defaults(func=cmd_commands_process)

    # admin
    p = sub.add_parser("admin", help="admin bot")
    sub_a = p.add_subparsers(dest="admin_command", required=True)
    pa = sub_a.add_parser("poll", help="fetch and process admin chat updates once")
    pa.set_defaults(func=cmd_admin_poll)

    # queue
    p = sub.add_parser("queue", help="inspect the post queue")
    sub_q = p.add_subparsers(dest="queue_command", required=True)
    pq = sub_q.add_parser("list", help="list live queue items")
    pq.add_argument("--all", action="store_true", help="include finished posts too")
    pq.set_defaults(func=cmd_queue_list)

    # enqueue
    p = sub.add_parser("enqueue", help="add a post (JSON file) to the queue")
    p.add_argument("file", help="path to a post JSON file, e.g. data/samples/sample_post.json")
    p.add_argument("--dry-run", action="store_true", help="validate and print only; do not save")
    p.set_defaults(func=cmd_enqueue)

    # platforms
    p = sub.add_parser("platforms", help="platform tools")
    sub_p = p.add_subparsers(dest="platforms_command", required=True)
    pp = sub_p.add_parser("healthcheck", help="run healthchecks and record them in state.json")
    pp.add_argument("--json", action="store_true", help="print machine-readable JSON")
    pp.set_defaults(func=cmd_platforms_healthcheck)

    # dashboard
    p = sub.add_parser("dashboard", help="encrypted static dashboard")
    sub_d = p.add_subparsers(dest="dashboard_command", required=True)
    pd = sub_d.add_parser("export", help="copy dashboard/ to docs/ and write the encrypted bundle")
    pd.add_argument("--out", default=None, help="output directory (default: paths.dashboard_out -> docs)")
    pd.add_argument("--static-only", action="store_true", help="copy static files and config.json but do not encrypt (no passphrase needed)")
    pd.add_argument("--passphrase", default=None, help="encryption passphrase (default: DASHBOARD_PASSPHRASE env); avoid in shared shells")
    pd.set_defaults(func=cmd_dashboard_export)

    # content run (Part 2)
    p = sub.add_parser("content", help="content pipeline: sources -> draft -> QC -> media -> queue")
    sub_ct = p.add_subparsers(dest="content_command", required=True)
    pcr = sub_ct.add_parser("run", help="run one content generation cycle")
    pcr.add_argument("--dry-run", action="store_true", help="offline preview drafts; never call LLM/network or save state/queue/media")
    pcr.add_argument("--language", action="append", default=[], help="only this language (fa/en); repeat or comma-separate")
    pcr.add_argument("--limit", type=int, default=None, help="max posts to generate this run (capped by writer.max_posts_per_run)")
    pcr.add_argument("--no-media", action="store_true", help="skip brand card rendering")
    pcr.add_argument("--json", action="store_true", help="print machine-readable JSON")
    pcr.set_defaults(func=cmd_content_run)

    # collect (Part 2)
    p = sub.add_parser("collect", help="fetch configured RSS/Atom feeds and update source health")
    p.add_argument("--dry-run", action="store_true", help="fetch and print only; do not save source health")
    p.add_argument("--feed", action="append", default=[], help="only this feed name; repeatable")
    p.add_argument("--limit", type=int, default=None, help="max items to keep")
    p.add_argument("--json", action="store_true", help="print machine-readable JSON")
    p.set_defaults(func=cmd_collect)

    # angles
    p = sub.add_parser("angles", help="inspect the editorial angle library")
    sub_an = p.add_subparsers(dest="angles_command", required=True)
    pan = sub_an.add_parser("list", help="list angles")
    pan.add_argument("--language", default="", help="filter by fa/en")
    pan.add_argument("--json", action="store_true", help="print machine-readable JSON")
    pan.set_defaults(func=cmd_angles_list)

    # reports (Part 4)
    p = sub.add_parser("reports", help="automated daily/weekly reports and growth tracking")
    sub_r = p.add_subparsers(dest="reports_command", required=True)
    prg = sub_r.add_parser("generate", help="generate one report now (writes data/reports)")
    prg.add_argument("--kind", default="daily", choices=["daily", "weekly"], help="daily or weekly (default: daily)")
    prg.add_argument("--day", default=None, help="period end day YYYY-MM-DD (Tehran local; default: today)")
    prg.add_argument("--force", action="store_true", help="overwrite an existing report file")
    prg.add_argument("--dry-run", action="store_true", help="build and print only; write no report/state")
    prg.add_argument("--json", action="store_true", help="print machine-readable JSON")
    prg.set_defaults(func=cmd_reports_generate)

    prd = sub_r.add_parser("due", help="generate reports due for yesterday/weekly (scheduled workflow)")
    prd.add_argument("--dry-run", action="store_true", help="report what is due without writing anything")
    prd.add_argument("--force", action="store_true", help="overwrite an existing report file if due")
    prd.add_argument("--notify", action="store_true", help="send generated report summaries to the admin chat")
    prd.add_argument("--json", action="store_true", help="print machine-readable JSON")
    prd.set_defaults(func=cmd_reports_due)

    prl = sub_r.add_parser("list", help="list stored report files")
    prl.add_argument("--limit", type=int, default=20, help="max reports (default: 20)")
    prl.add_argument("--json", action="store_true", help="print machine-readable JSON")
    prl.set_defaults(func=cmd_reports_list)

    prs = sub_r.add_parser("show", help="print the latest stored report summary")
    prs.add_argument("--kind", default=None, help="daily or weekly (default: latest of either)")
    prs.add_argument("--json", action="store_true", help="print machine-readable JSON")
    prs.set_defaults(func=cmd_reports_show)

    prgrow = sub_r.add_parser("growth", help="record a channel member-count snapshot")
    prgrow.add_argument("platform", help="platform name (telegram, bale, ...)")
    prgrow.add_argument("members", help="member count (non-negative integer)")
    prgrow.add_argument("--day", default=None, help="day YYYY-MM-DD (Tehran local; default: today)")
    prgrow.add_argument("--dry-run", action="store_true", help="print only; do not save state")
    prgrow.add_argument("--json", action="store_true", help="print machine-readable JSON")
    prgrow.set_defaults(func=cmd_reports_growth)

    # alert
    p = sub.add_parser("alert", help="send a short alert to the admin chat (best effort)")
    p.add_argument("text", help="alert text")
    p.set_defaults(func=cmd_alert)

    return parser


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except ConfigError as exc:
        print(f"❌ configuration error: {exc}", file=sys.stderr)
        return 2
    except BotError as exc:
        print(f"❌ {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
