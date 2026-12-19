"""Part 2 content pipeline tests: orchestration, angle selection, QC loop, media, sources."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from datetime import date, timedelta
from email.utils import format_datetime
from pathlib import Path

from bot.config import Config
from bot.content import (
    Angle,
    create_owner_post,
    load_angles,
    normalize_draft,
    offline_draft,
    owner_missing_facts,
    posts_count_today,
    propose_angles,
    run_content_pipeline,
    run_editorial_review,
    select_angle,
)
from bot.errors import LLMError
from bot.llm import LLMResult
from bot.models import Post, Variant, STATUS_NEEDS_IMAGE, STATUS_QUEUED
from bot.queue import QueueStore
from bot.sources import SourceItem
from bot.state import StateStore
from bot.utils import parse_iso, to_iso

from tests.helpers import NOW, TempProject, env, make_post

ANGLE_RE = re.compile(r"^Angle id \(must be returned unchanged\): (\S+)$", re.MULTILINE)
TYPE_RE = re.compile(r"^Post type \(type_hint\): (\S+)$", re.MULTILINE)
TITLE_RE = re.compile(r"^Title: (.+)$", re.MULTILINE)


def content_project(tmp: str, *, extra: dict | None = None, platforms: dict | None = None) -> TempProject:
    base = {
        "content": {
            "approval": {"mode": "off"},
            "similarity": {"threshold": 0.95, "compare_last": 30},
            "hashtags": {"min": 0, "max": 3},
            "qc": {"min_score": 6.5, "rewrite_below": 7.0, "max_rewrites": 1},
            "diversity": {"angle_cooldown_days": 30, "entity_cooldown_days": 5},
        },
        "writer": {"max_posts_per_run": 3, "lead_minutes": 15, "slot_round_minutes": 5},
        "sources": {"enabled": False, "feeds": []},
        "media": {"enabled": True, "required": False, "keep_days": 14},
        "schedule": {"default_jitter_minutes": 0, "min_gap_minutes": 45},
    }
    if extra:
        for key, value in extra.items():
            if isinstance(value, dict) and isinstance(base.get(key), dict):
                base[key] = _deep_merge(base[key], value)
            else:
                base[key] = value
    return TempProject(tmp, extra=base, platforms=platforms)


def _deep_merge(a: dict, b: dict) -> dict:
    out = dict(a)
    for key, value in b.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def draft_from_prompt(user: str, n: int, *, bad: bool = False) -> dict:
    lang = "fa" if "Language: fa" in user else "en"
    angle_id = ANGLE_RE.search(user).group(1)
    type_hint = TYPE_RE.search(user).group(1)
    has_source = "SOURCE EXCERPT" in user
    if lang == "fa":
        title = (
            f"راهنمای کاربردی: تمرین کوتاه برای {angle_id}"
            if has_source else f"راهنمای کاربردی {n}: تمرین کوتاه برای {angle_id}"
        )
        body_blocks = [
            {
                "kind": "paragraph",
                "text": (
                    ("در این تمرین یک کار مشخص انتخاب می‌کنیم و خروجی را قدم به قدم بررسی می‌کنیم. "
                     if has_source else
                     f"در این تمرین شماره {n} یک کار مشخص انتخاب می‌کنیم و خروجی را قدم به قدم بررسی می‌کنیم. ")
                    + f"موضوع این نوبت {angle_id} است و متن را کوتاه و روشن نگه می‌داریم."
                ),
            },
            {
                "kind": "list",
                "items": [
                    ("هدف تمرین را در یک جمله بنویس" if has_source else f"هدف تمرین {n} را در یک جمله بنویس"),
                    "یک نمونهٔ خروجی ساده نشان بده",
                    "خروجی نهایی را کوتاه و روشن کن",
                ],
            },
        ]
        tags = ["#هوش_مصنوعی"]
    else:
        title = (
            f"Practical guide: a short exercise for {angle_id}"
            if has_source else f"Practical guide {n}: a short exercise for {angle_id}"
        )
        body_blocks = [
            {
                "kind": "paragraph",
                "text": (
                    ("In this exercise we pick one concrete task and review the output step by step. "
                     if has_source else
                     f"In exercise {n} we pick one concrete task and review the output step by step. ")
                    + f"This round focuses on {angle_id} and keeps the result short and clear."
                ),
            },
            {
                "kind": "list",
                "items": [
                    ("Write the goal in one sentence" if has_source else f"Write the goal for exercise {n} in one sentence"),
                    "Show one simple example output",
                    "Edit the final output for clarity",
                ],
            },
        ]
        tags = ["#AI"]
    facts: list[dict] = []
    if "SOURCE EXCERPT" in user:
        match = TITLE_RE.search(user)
        facts = [{"claim": match.group(1).strip() if match else "منبع", "source": "source"}]
    if bad:
        title = "این تمرین تضمینی و بدون نقص است"
    return {
        "title": title,
        "type": type_hint,
        "entities": [],
        "angle": angle_id,
        "body_blocks": body_blocks,
        "facts": facts,
        "hashtags": tags,
        "cta": None,
        "editorial_note": "",
    }


class TemplateLLM:
    """Fake LLM returning deterministic, varied, QC-clean drafts."""

    def __init__(self) -> None:
        self.calls = 0
        self.prompts: list[str] = []

    def generate_json(self, system: str, user: str, cache_salt: str = "") -> LLMResult:
        self.calls += 1
        self.prompts.append(user)
        return LLMResult(data=draft_from_prompt(user, self.calls), provider="fake", model="fake-1")


class ScriptedLLM:
    def __init__(self, behaviours):
        self.behaviours = list(behaviours)
        self.calls = 0
        self.prompts: list[str] = []

    def generate_json(self, system: str, user: str, cache_salt: str = "") -> LLMResult:
        self.calls += 1
        self.prompts.append(user)
        if not self.behaviours:
            raise LLMError("script exhausted")
        behaviour = self.behaviours.pop(0)
        if isinstance(behaviour, Exception):
            raise behaviour
        if callable(behaviour):
            return behaviour(user, self.calls)
        return LLMResult(data=dict(behaviour), provider="scripted", model="m1")


class FakeMediaRenderer:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[str] = []

    def render_cards(self, cards, out_dir: Path, image_type: str = "png") -> list[Path]:
        self.calls.append(str(out_dir))
        if self.fail:
            raise RuntimeError("renderer exploded")
        out_dir.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        for card in cards:
            path = out_dir / f"{card['name']}.{image_type}"
            path.write_bytes(b"fake-image")
            written.append(path)
        return written


class FakeRssSession:
    def __init__(self, body: str) -> None:
        self.body = body
        self.calls: list[str] = []

    def get(self, url, **kwargs):
        self.calls.append(url)
        return FakeRssResponse(200, self.body)


class FakeRssResponse:
    def __init__(self, status_code: int, text: str) -> None:
        self.status_code = status_code
        self.text = text
        self.content = text.encode("utf-8")


NEWS_RSS = """<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>{title}</title><link>{link}</link><pubDate>{pubdate}</pubDate>
<description>خلاصهٔ کوتاه خبر آزمایشی دربارهٔ هوش مصنوعی.</description></item>
</channel></rss>"""


def _write_angles(project: TempProject, angles: list[dict]) -> None:
    project.cfg.path("angles").write_text(json.dumps({"schema_version": 2, "angles": angles}, ensure_ascii=False), encoding="utf-8")


class AngleTests(unittest.TestCase):
    def test_real_angle_library_has_100_plus_fa_and_en(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp)
            angles = load_angles(project.cfg)
            self.assertGreaterEqual(len(angles), 118)
            self.assertGreaterEqual(sum(1 for a in angles if a.lang == "fa"), 100)
            self.assertGreaterEqual(sum(1 for a in angles if a.lang == "en"), 18)
            self.assertEqual(len({a.id for a in angles}), len(angles))
            valid_types = {"tool_of_day", "tutorial", "short_tip", "explainer", "comparison", "guide", "news", "challenge"}
            self.assertTrue(all(a.type_hint in valid_types for a in angles))
            self.assertTrue(all(a.media_hint in ("quote_card", "tip_card", "tool_of_day") for a in angles))
            self.assertTrue(any(a.needs_source for a in angles))
            self.assertTrue(all(a.text.strip() for a in angles))

    def test_select_angle_respects_cooldowns_reserved_source_and_relaxes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp)
            cfg = project.cfg
            state = StateStore.load(cfg.path("state"))
            queue = QueueStore.load(cfg.path("queue"))
            angles = [
                Angle(id="a1", label="یک", lang="fa", type_hint="tutorial", text="متن یک", tags=["x"]),
                Angle(id="a2", label="دو", lang="fa", type_hint="tutorial", text="متن دو", tags=[]),
                Angle(id="news1", label="خبر", lang="fa", type_hint="news", text="خبر", tags=[], needs_source=True),
                Angle(id="en1", label="One", lang="en", type_hint="short_tip", text="text", tags=[]),
            ]
            today = date(2026, 12, 17)
            chosen, warnings = select_angle(cfg, state, angles, "fa", queue=queue, today=today, day="2026-12-17", source_available=False)
            self.assertIn(chosen.id, {"a1", "a2"})  # news excluded without a source
            self.assertEqual(warnings, [])

            # Reserved angle is skipped.
            other = "a2" if chosen.id == "a1" else "a1"
            second, _ = select_angle(cfg, state, angles, "fa", queue=queue, today=today, reserved=[chosen.id], source_available=False, day="2026-12-17")
            self.assertEqual(second.id, other)

            # All fresh angles on cooldown -> relaxes with a warning and picks least recently used.
            state.data["angle_usage"]["a1"] = "2026-12-17"
            state.data["angle_usage"]["a2"] = "2026-12-16"
            relaxed, warnings2 = select_angle(cfg, state, angles, "fa", queue=queue, today=today, source_available=False, day="2026-12-17")
            self.assertEqual(relaxed.id, "a2")  # older usage wins
            self.assertTrue(any("cooldown relaxed" in warning for warning in warnings2))

            # Needs-source angle appears only when a source is available.
            news, _ = select_angle(cfg, state, angles, "fa", queue=queue, today=today, source_available=True, reserved=["a1", "a2"], day="2026-12-17")
            self.assertEqual(news.id, "news1")
            none, _ = select_angle(cfg, state, angles, "fa", queue=queue, today=today, source_available=False, reserved=["a1", "a2"], day="2026-12-17")
            self.assertIsNone(none)

            # Language filter and live queue angle exclusion.
            en, _ = select_angle(cfg, state, angles, "en", queue=queue, today=today, day="2026-12-17")
            self.assertEqual(en.id, "en1")
            live = make_post("p_live_angle", now=NOW)
            live.angle = "en1"
            live.type = "short_tip"
            queue.add(live)
            en2, _ = select_angle(cfg, state, angles, "en", queue=queue, today=today, day="2026-12-17")
            # Only angle for en is live -> fallback still returns it with relaxed warning.
            self.assertEqual(en2.id, "en1")

    def test_select_angle_skips_angles_rejected_today(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp)
            cfg = project.cfg
            state = StateStore.load(cfg.path("state"))
            angles = [
                Angle(id="a1", label="یک", lang="fa", type_hint="tutorial", text="متن یک", tags=[]),
                Angle(id="a2", label="دو", lang="fa", type_hint="tutorial", text="متن دو", tags=[]),
                Angle(id="a3", label="سه", lang="fa", type_hint="tutorial", text="متن سه", tags=[]),
            ]
            state.data["editor_log"] = {
                "2026-12-17": {"rejected": [{"angle": "a1"}, {"angle": "a2"}]},
            }
            chosen, warnings = select_angle(
                cfg, state, angles, "fa", today=date(2026, 12, 17), day="2026-12-17",
            )
            self.assertEqual(chosen.id, "a3")
            self.assertEqual(warnings, [])

    def test_offline_draft_and_normalize_draft(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp)
            cfg = project.cfg
            angle = Angle(id="tip1", label="نکتهٔ کوتاه", lang="fa", type_hint="short_tip", text="یک نکتهٔ ساده", tags=[])
            draft = offline_draft(angle, "fa")
            self.assertIn("dry-run", draft["editorial_note"])
            self.assertEqual(draft["cta"], None)
            self.assertEqual(draft["angle"], "tip1")
            normalized = normalize_draft(
                {
                    "title": "  عنوان   تازه  ",
                    "type": "bogus",
                    "entities": ["A", "A", ""],
                    "body_blocks": [
                        {"kind": "paragraph", "text": "  متن   تست  "},
                        {"kind": "list", "items": ["یک", "دو"]},
                        {"kind": "list", "items": ["تنها"]},
                        {"kind": "poll", "question": "کدام؟", "options": ["بله", "خیر"]},
                        {"kind": "unknown", "text": "حذف"},
                        {"kind": "quote", "text": "نقل", "attribution": "گوینده"},
                    ],
                    "facts": [{"claim": "ادعا", "source": "internal"}, {"claim": "", "source": "x"}],
                    "hashtags": "#اول #دوم #سوم #چهارم",
                    "cta": {"url": "https://evil.example"},
                },
                cfg=cfg, angle=angle, language="fa", source_item=None,
            )
            self.assertEqual(normalized["title"], "عنوان تازه")
            self.assertEqual(normalized["type"], "short_tip")  # invalid type falls back to angle
            self.assertEqual(normalized["entities"], ["A"])
            self.assertEqual(len(normalized["body_blocks"]), 4)
            self.assertEqual(normalized["body_blocks"][1]["kind"], "list")
            self.assertEqual(normalized["body_blocks"][2]["kind"], "poll")
            self.assertEqual(normalized["facts"], [{"claim": "ادعا", "source": "internal"}])
            self.assertEqual(normalized["hashtags"], ["#اول", "#دوم", "#سوم"])
            self.assertIsNone(normalized["cta"])
            with self.assertRaises(LLMError):
                normalize_draft({"title": "", "body_blocks": []}, cfg=cfg, angle=angle, language="fa", source_item=None)
            with self.assertRaises(LLMError):
                normalize_draft({"title": "x", "body_blocks": []}, cfg=cfg, angle=angle, language="fa", source_item=None)


class EditorialAndOwnerTests(unittest.TestCase):
    def test_editorial_review_pass_fail_and_offline_fallback(self) -> None:
        class EditorialLLM:
            def __init__(self, score: float) -> None:
                self.score = score
                self.prompts: list[str] = []

            def generate_json(self, system: str, user: str, cache_salt: str = "") -> LLMResult:
                self.prompts.append(user)
                return LLMResult(
                    data={"score": self.score, "passed": self.score >= 6.5, "issues": ["لحن کمی خشک است"]},
                    provider="editorial-fake", model="e1",
                )

        with tempfile.TemporaryDirectory() as tmp:
            cfg = content_project(tmp, extra={"content": {"editorial": {"enabled": True, "min_score": 6.5}}}).cfg
            post = make_post("p_edit")
            report = {"score": 8.0, "hard_fail": False, "issues": []}
            good = run_editorial_review(cfg, post, report, service=EditorialLLM(8.0), day="2026-12-17", language="fa")
            self.assertTrue(good["enabled"])
            self.assertTrue(good["passed"])
            self.assertEqual(good["provider"], "editorial-fake")
            low = run_editorial_review(cfg, post, report, service=EditorialLLM(4.0), day="2026-12-17", language="fa")
            self.assertFalse(low["passed"])
            self.assertIn("لحن", low["issues"][0])

            class BrokenLLM:
                def generate_json(self, system: str, user: str, cache_salt: str = "") -> LLMResult:
                    raise LLMError("provider down")

            fallback = run_editorial_review(cfg, post, report, service=BrokenLLM(), day="2026-12-17", language="fa")
            self.assertTrue(fallback["fallback"])
            self.assertEqual(fallback["provider"], "offline_fallback")
            self.assertTrue(fallback["passed"])
            dry = run_editorial_review(cfg, post, report, dry_run=True, llm_service=None, day="2026-12-17")
            self.assertTrue(dry["fallback"])
            self.assertIn("dry-run", dry["fallback_reason"])

            disabled = content_project(tmp + "_2").cfg
            off = run_editorial_review(disabled, post, report, service=EditorialLLM(1.0))
            self.assertFalse(off["enabled"])
            self.assertTrue(off["passed"])

    def test_editorial_low_score_rejects_post_in_pipeline(self) -> None:
        class EditorialLLM(TemplateLLM):
            def generate_json(self, system: str, user: str, cache_salt: str = "") -> LLMResult:
                if "senior editor" in user:
                    return LLMResult(data={"score": 3.0, "passed": False, "issues": ["مصنوعی"]}, provider="editorial", model="e1")
                return super().generate_json(system, user, cache_salt)

        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp, extra={"content": {"editorial": {"enabled": True, "min_score": 6.5}}})
            summary = run_content_pipeline(
                project.cfg, now=NOW, llm_service=EditorialLLM(), limit=1, languages=["fa"],
                renderer=FakeMediaRenderer(),
            )
            self.assertEqual(summary.generated, [])
            self.assertTrue(summary.rejected)
            self.assertEqual(summary.rejected[0]["reason"], "editorial_low_score")
            self.assertIn("editorial_low_score", summary.rejected[0]["issue_codes"])
            self.assertEqual(QueueStore.load(project.cfg.path("queue")).posts, [])

    def test_owner_post_offline_dry_run_and_queue_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(
                tmp,
                extra={"media": {"enabled": False}, "content": {"owner": {"polish": False}}},
            )
            state = StateStore.load(project.cfg.path("state"))
            queue = QueueStore.load(project.cfg.path("queue"))
            dry = create_owner_post(
                project.cfg, state, queue, "ایدهٔ من: سه تمرین کوتاه برای معلم‌ها با هوش مصنوعی",
                kind="idea", now=NOW, dry_run=True,
            )
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["post"].origin, "owner")
            self.assertEqual(queue.posts, [])
            self.assertEqual(state.data.get("owner_inputs"), [])

            outcome = create_owner_post(
                project.cfg, state, queue, "ایدهٔ من: سه تمرین کوتاه برای معلم‌ها با هوش مصنوعی",
                kind="idea", by="admin_bot", now=NOW, dry_run=False,
            )
            self.assertTrue(outcome["ok"], outcome)
            self.assertEqual(outcome["provider"], "offline")
            post = queue.find(outcome["post_id"])
            self.assertIsNotNone(post)
            self.assertEqual(post.origin, "owner")
            self.assertEqual(post.variants["telegram"].status, "awaiting_approval")
            self.assertTrue(state.data["owner_inputs"])
            self.assertEqual(state.data["owner_inputs"][-1]["kind"], "idea")
            self.assertIn("owner_idea", post.angle)

    def test_owner_llm_polish_preserves_facts_or_falls_back(self) -> None:
        class OwnerLLM:
            def __init__(self, drop_number: bool = False) -> None:
                self.drop_number = drop_number

            def generate_json(self, system: str, user: str, cache_salt: str = "") -> LLMResult:
                body = "ChatGPT یک ابزار مفید برای معلم‌ها است." if self.drop_number else "ChatGPT در ۲۰۲۶ با قیمت ۲۰ دلار یک ابزار مفید برای معلم‌ها است."
                return LLMResult(data={
                    "title": "ایدهٔ کاربردی برای معلم‌ها با ChatGPT",
                    "type": "short_tip",
                    "entities": ["ChatGPT"],
                    "angle": "owner_idea",
                    "body_blocks": [
                        {"kind": "paragraph", "text": body},
                        {"kind": "paragraph", "text": "یک تمرین کوچک امروز انجام بده."},
                    ],
                    "facts": [],
                    "hashtags": ["#هوش_مصنوعی"],
                    "cta": None,
                    "editorial_note": "",
                }, provider="owner-fake", model="o1")

        original = "ایده: دربارهٔ ChatGPT در سال ۲۰۲۶ و قیمت ۲۰ دلار بنویس"
        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp, extra={"media": {"enabled": False}})
            state = StateStore.load(project.cfg.path("state"))
            queue = QueueStore.load(project.cfg.path("queue"))
            kept = create_owner_post(
                project.cfg, state, queue, original, kind="idea", now=NOW,
                llm_service=OwnerLLM(drop_number=False),
            )
            self.assertTrue(kept["ok"], kept)
            self.assertEqual(kept["provider"], "owner-fake")
            self.assertIn("ChatGPT", kept["post"].title)
            dropped = create_owner_post(
                project.cfg, state, queue, original, kind="idea", now=NOW + timedelta(minutes=1),
                llm_service=OwnerLLM(drop_number=True),
            )
            self.assertTrue(dropped["ok"], dropped)
            self.assertEqual(dropped["provider"], "offline")
            self.assertTrue(any("حفظ نکرده" in warning for warning in dropped["warnings"]))
            self.assertIn("۲۰", " ".join(block.get("text", "") for block in dropped["post"].body_blocks))

    def test_owner_missing_facts_and_proposed_angles(self) -> None:
        missing = owner_missing_facts(
            "دربارهٔ ChatGPT و ۲۰ دلار و https://example.com/x بنویس",
            {"title": "متن بدون جزئیات", "body_blocks": [{"kind": "paragraph", "text": "فقط متن"}]},
        )
        self.assertTrue(any("ChatGPT" in item for item in missing))
        self.assertIn("20", missing)
        self.assertTrue(any("example.com" in item for item in missing))

        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp)
            state = StateStore.load(project.cfg.path("state"))
            queue = QueueStore.load(project.cfg.path("queue"))
            item = SourceItem(
                id="feed-x:1", source="feed-x", title="OpenAI مدل تازه‌ای معرفی کرد",
                url="https://news.example/item", summary="مدل تازه سریع‌تر است.",
                published_at=to_iso(NOW - timedelta(hours=1)), language="fa",
            )
            proposals = propose_angles(
                project.cfg, state, queue,
                source_items=[item],
                trends=[{"topic": "openai", "sources": ["feed-x"], "sample_titles": ["OpenAI"], "breaking": True}],
                now=NOW,
            )
            origins = {row["origin"] for row in proposals}
            self.assertIn("source", origins)
            self.assertIn("trend", origins)
            self.assertTrue(any(row["origin"] == "gap" for row in proposals))
            added = state.add_proposed_angles(proposals)
            self.assertTrue(added)
            self.assertEqual(len(state.proposed_angles()), len(added))
            again = propose_angles(project.cfg, state, queue, source_items=[item], now=NOW + timedelta(minutes=1))
            self.assertFalse({row["id"] for row in again} & {row["id"] for row in added})
            state.add_proposed_angles(again)
            third = propose_angles(project.cfg, state, queue, source_items=[item], now=NOW + timedelta(minutes=2))
            self.assertEqual(state.add_proposed_angles(third), [])


class PipelineTests(unittest.TestCase):
    def test_offline_dry_run_no_writes_deterministic_and_no_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp, extra={"sources": {"enabled": True}})
            summary = run_content_pipeline(project.cfg, now=NOW, dry_run=True)
            self.assertTrue(summary.dry_run)
            self.assertEqual(len(summary.generated), 3)
            self.assertEqual([item["language"] for item in summary.generated], ["fa", "en", "fa"])
            self.assertEqual([item["provider"] for item in summary.generated], ["offline"] * 3)
            self.assertEqual(summary.errors, [])
            self.assertTrue(all(item["score"] >= 6.5 for item in summary.generated))
            self.assertTrue(all("dry-run" in " ".join(item["warnings"]) or "font" in " ".join(item["warnings"]) for item in summary.generated))
            self.assertTrue(summary.collection.get("skipped"))
            self.assertFalse(project.cfg.path("state").exists())
            self.assertFalse(project.cfg.path("queue").exists())
            self.assertFalse((project.root / "media" / "generated").exists())

            again = run_content_pipeline(project.cfg, now=NOW, dry_run=True)
            self.assertEqual([item["post_id"] for item in summary.generated], [item["post_id"] for item in again.generated])
            self.assertEqual([item["angle"] for item in summary.generated], [item["angle"] for item in again.generated])
            self.assertEqual([item["platforms"] for item in summary.generated], [item["platforms"] for item in again.generated])

    def test_dry_run_with_injected_llm_still_does_not_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp)
            llm = TemplateLLM()
            summary = run_content_pipeline(project.cfg, now=NOW, dry_run=True, llm_service=llm, limit=1, languages=["fa"], renderer=FakeMediaRenderer())
            self.assertEqual(len(summary.generated), 1)
            self.assertEqual(summary.generated[0]["provider"], "fake")
            self.assertEqual(llm.calls, 1)
            self.assertFalse(project.cfg.path("state").exists())
            self.assertFalse(project.cfg.path("queue").exists())
            self.assertFalse((project.root / "media" / "generated").exists())

    def test_live_pipeline_saves_queue_state_media_and_enforces_daily_caps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp)
            cfg = project.cfg
            llm = TemplateLLM()
            renderer = FakeMediaRenderer()
            summary = run_content_pipeline(cfg, now=NOW, llm_service=llm, renderer=renderer)
            self.assertEqual(len(summary.generated), 3, summary.lines())
            self.assertEqual([item["language"] for item in summary.generated], ["fa", "en", "fa"])
            self.assertTrue(cfg.path("state").exists())
            self.assertTrue(cfg.path("queue").exists())
            queue = QueueStore.load(cfg.path("queue"))
            state = StateStore.load(cfg.path("state"))
            self.assertEqual(len(queue.posts), 3)
            by_id = {post.id: post for post in queue.posts}
            for entry in summary.generated:
                post = by_id[entry["post_id"]]
                self.assertEqual(post.origin, "pipeline")
                self.assertEqual(set(post.variants), {"telegram"})
                variant = post.variants["telegram"]
                self.assertEqual(variant.status, STATUS_QUEUED)
                scheduled = parse_iso(variant.scheduled_at)
                self.assertIsNotNone(scheduled)
                local = scheduled.astimezone(cfg.tz)
                self.assertGreaterEqual(local.hour * 60 + local.minute, 8 * 60)
                self.assertLessEqual(local.hour * 60 + local.minute, 23 * 60)
                self.assertGreater(scheduled, NOW)
                self.assertEqual(post.quality["score"], entry["score"])
                self.assertTrue(post.quality["media"]["ok"])
                self.assertTrue(post.media)
                self.assertTrue((project.root / post.media[0]["path"]).exists())
                self.assertEqual(post.cta, None)  # CTA disabled in copied data/cta.yaml
            # Slots are spaced by at least min_gap.
            stamps = sorted(parse_iso(by_id[e["post_id"]].variants["telegram"].scheduled_at) for e in summary.generated)
            for left, right in zip(stamps, stamps[1:]):
                self.assertGreaterEqual((right - left).total_seconds(), 45 * 60 - 1)
            day = summary.day
            self.assertEqual(state.data["stats"]["generated"], 3)
            self.assertEqual(len(state.data["plan"][day]["posts"]), 3)
            self.assertEqual(state.data["daily"][day]["planned"]["telegram"], 3)
            self.assertEqual(len(state.data["editor_log"][day]["generated"]), 3)
            self.assertEqual(posts_count_today(cfg, queue, day), {"fa": 2, "en": 1})

            # Second run (timestamps shifted within the same local day) fills more of today's quota.
            later = NOW + timedelta(minutes=30)
            summary2 = run_content_pipeline(cfg, now=later, llm_service=llm, renderer=renderer)
            self.assertEqual(len(summary2.generated), 3, summary2.lines())
            later_queue = QueueStore.load(cfg.path("queue"))
            self.assertEqual(posts_count_today(cfg, later_queue, day), {"fa": 4, "en": 2})
            self.assertEqual(len(StateStore.load(cfg.path("state")).data["editor_log"][day]["generated"]), 6)

            summary3 = run_content_pipeline(cfg, now=later + timedelta(minutes=30), llm_service=llm, renderer=renderer)
            self.assertEqual([item["language"] for item in summary3.generated], ["fa"])
            queue3 = QueueStore.load(cfg.path("queue"))
            self.assertEqual(posts_count_today(cfg, queue3, day), {"fa": 5, "en": 2})

            before_calls = llm.calls
            summary4 = run_content_pipeline(cfg, now=later + timedelta(minutes=60), llm_service=llm, renderer=renderer)
            self.assertEqual(summary4.generated, [])
            self.assertEqual(summary4.skipped_reason, "daily target already reached")
            self.assertEqual(llm.calls, before_calls)

    def test_limit_zero_and_language_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp)
            llm = TemplateLLM()
            zero = run_content_pipeline(project.cfg, now=NOW, llm_service=llm, limit=0, renderer=FakeMediaRenderer())
            self.assertEqual(zero.generated, [])
            self.assertEqual(zero.skipped_reason, "limit is zero")
            self.assertEqual(llm.calls, 0)
            self.assertFalse(project.cfg.path("queue").exists())

            only_en = run_content_pipeline(project.cfg, now=NOW, llm_service=llm, limit=1, languages=["en"], renderer=FakeMediaRenderer())
            self.assertEqual([item["language"] for item in only_en.generated], ["en"])
            self.assertEqual(only_en.generated[0]["angle"][:0], "")

    def test_rewrite_loop_accepts_second_draft(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp, extra={"content": {"similarity": {"threshold": 0.95}}})
            llm = ScriptedLLM([
                lambda user, n: draft_from_prompt(user, n, bad=True),
                lambda user, n: draft_from_prompt(user, n, bad=False),
            ])
            summary = run_content_pipeline(project.cfg, now=NOW, llm_service=llm, limit=1, languages=["fa"], renderer=FakeMediaRenderer())
            self.assertEqual(len(summary.generated), 1, summary.lines())
            self.assertEqual(llm.calls, 2)
            self.assertEqual(summary.rejected, [])
            self.assertIn("REWRITE REQUEST", llm.prompts[1])
            self.assertIn("تضمینی", llm.prompts[1])
            post = QueueStore.load(project.cfg.path("queue")).posts[0]
            self.assertEqual(post.quality["rewritten"], 1)
            self.assertNotIn("تضمینی", post.title)
            self.assertTrue(post.quality["passed"])

    def test_rejected_drafts_are_not_queued_and_errors_are_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp)
            bad = lambda user, n: draft_from_prompt(user, n, bad=True)
            llm = ScriptedLLM([bad, bad, bad, bad])
            summary = run_content_pipeline(project.cfg, now=NOW, llm_service=llm, limit=1, languages=["fa"], renderer=FakeMediaRenderer())
            self.assertEqual(summary.generated, [])
            self.assertEqual(len(summary.rejected), 2)  # two different angles tried, both rejected
            self.assertTrue(all(item["hard_fail"] for item in summary.rejected))
            self.assertIn("banned_phrase_high", summary.rejected[0]["issue_codes"])
            self.assertEqual(llm.calls, 4)  # generation + rewrite for each of two angles
            queue = QueueStore.load(project.cfg.path("queue"))
            self.assertEqual(queue.posts, [])

        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp)
            llm = ScriptedLLM([LLMError("provider down"), LLMError("provider still down")])
            summary = run_content_pipeline(project.cfg, now=NOW, llm_service=llm, limit=1, languages=["fa"], renderer=FakeMediaRenderer())
            self.assertEqual(summary.generated, [])
            self.assertEqual(len(summary.errors), 2)
            self.assertTrue(all("generation failed" in error for error in summary.errors))
            self.assertEqual(QueueStore.load(project.cfg.path("queue")).posts, [])

    def test_media_failure_falls_back_to_text_only_unless_required(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp)
            summary = run_content_pipeline(
                project.cfg, now=NOW, llm_service=TemplateLLM(), limit=1, languages=["fa"],
                renderer=FakeMediaRenderer(fail=True),
            )
            self.assertEqual(len(summary.generated), 1)
            post = QueueStore.load(project.cfg.path("queue")).posts[0]
            self.assertEqual(post.media, [])
            self.assertFalse(post.quality["media"]["ok"])
            self.assertIn("render failed", post.quality["media"]["error"])
            self.assertEqual(post.variants["telegram"].status, STATUS_QUEUED)
            self.assertNotIn("نیاز به تصویر", post.editorial_note)
            self.assertTrue(any("media (" in warning for warning in summary.warnings))

        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp, extra={"media": {"required": True}})
            summary = run_content_pipeline(
                project.cfg, now=NOW, llm_service=TemplateLLM(), limit=1, languages=["fa"],
                renderer=FakeMediaRenderer(fail=True),
            )
            self.assertEqual(len(summary.generated), 1)
            post = QueueStore.load(project.cfg.path("queue")).posts[0]
            self.assertEqual(post.variants["telegram"].status, STATUS_NEEDS_IMAGE)
            self.assertIn("نیاز به تصویر", post.editorial_note)
            self.assertTrue(any("media.required=true" in warning for warning in summary.generated[0]["warnings"]))

    def test_no_media_flag_skips_rendering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp)
            renderer = FakeMediaRenderer()
            summary = run_content_pipeline(project.cfg, now=NOW, llm_service=TemplateLLM(), limit=1, languages=["fa"], no_media=True, renderer=renderer)
            self.assertEqual(len(summary.generated), 1)
            self.assertEqual(renderer.calls, [])
            post = QueueStore.load(project.cfg.path("queue")).posts[0]
            self.assertEqual(post.media, [])
            self.assertEqual(post.variants["telegram"].status, STATUS_QUEUED)

    def test_sources_are_collected_used_and_marked_seen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(
                tmp,
                extra={
                    "media": {"enabled": False},
                    "sources": {
                        "enabled": True,
                        "max_age_hours": 72,
                        "extract_full_text": False,
                        "feeds": [{"name": "feed-x", "url": "https://feed.example/rss", "language": "fa", "weight": 1.0, "enabled": True}],
                    },
                },
            )
            _write_angles(project, [
                {"id": "news_test", "label": "خبر تازه", "lang": "fa", "type_hint": "news", "text": "یک خبر تازه را خلاصه کن", "tags": ["news"], "needs_source": True, "media_hint": "quote_card"},
            ])
            fresh = format_datetime(NOW - timedelta(hours=1))
            rss = NEWS_RSS.format(title="خبر آزمایشی دربارهٔ هوش مصنوعی", link="https://news.example/item", pubdate=fresh)
            session = FakeRssSession(rss)
            summary = run_content_pipeline(
                project.cfg, now=NOW, llm_service=TemplateLLM(), limit=1, languages=["fa"], session=session,
            )
            self.assertEqual(len(summary.generated), 1, summary.lines())
            self.assertEqual(summary.collection["new_items"], 1)
            post = QueueStore.load(project.cfg.path("queue")).posts[0]
            self.assertEqual(post.source["url"], "https://news.example/item")
            self.assertEqual(post.facts[0]["source"], "source")
            self.assertEqual(post.angle, "news_test")
            state = StateStore.load(project.cfg.path("state"))
            self.assertTrue(state.data["proposed_angles"])
            self.assertTrue(any(key.startswith("url:") or key.startswith("feed-x:") for key in state.data["seen"]))
            self.assertEqual(state.data["sources_health"]["feed-x"]["status"], "ok")
            self.assertIn(summary.day, state.data["sources_daily"])

            # Same item on the next run is seen -> no source -> needs_source angle unavailable.
            second = run_content_pipeline(
                project.cfg, now=NOW + timedelta(minutes=20), llm_service=TemplateLLM(), limit=1, languages=["fa"], session=session,
            )
            self.assertEqual(second.generated, [])
            self.assertEqual(second.collection["new_items"], 0)
            self.assertTrue(any("no available angle" in warning for warning in second.warnings))

    def test_no_enabled_platform_returns_clean_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = content_project(tmp, platforms={"telegram": {"enabled": False}, "bale": {"enabled": False}})
            summary = run_content_pipeline(project.cfg, now=NOW, dry_run=True)
            self.assertEqual(summary.generated, [])
            self.assertEqual(summary.skipped_reason, "no_targets")
            self.assertTrue(any("no enabled platform" in error for error in summary.errors))
            self.assertFalse(project.cfg.path("state").exists())

    def test_cli_dry_run_and_validate_helpers_exist(self) -> None:
        # Lightweight check that the CLI parser exposes the Part 2 commands.
        from bot.cli import build_parser

        parser = build_parser()
        args = parser.parse_args(["content", "run", "--dry-run", "--language", "fa,en", "--limit", "1", "--no-media"])
        self.assertEqual(args.func.__name__, "cmd_content_run")
        self.assertTrue(args.dry_run)
        self.assertEqual(args.language, ["fa,en"])
        args2 = parser.parse_args(["collect", "--dry-run", "--json", "--feed", "x"])
        self.assertEqual(args2.func.__name__, "cmd_collect")
        args3 = parser.parse_args(["angles", "list", "--language", "en"])
        self.assertEqual(args3.func.__name__, "cmd_angles_list")


if __name__ == "__main__":
    unittest.main()
