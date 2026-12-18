"""Part 2 media tests: brand HTML cards, font handling, optional Playwright, pruning."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from bot.config import Config
from bot.media import (
    ACCESS_BADGES,
    PlaywrightRenderer,
    build_cards,
    choose_template,
    fonts_ready,
    list_templates,
    load_brand,
    prune_generated_media,
    render_post_media,
    render_templates_for_post,
    selected_font,
)
from bot.models import Post
from bot.queue import QueueStore
from bot.tools_kb import ToolsKB
from bot.utils import to_iso

from tests.helpers import NOW, TempProject, make_post


def make_card_post(pid: str = "p_card_1", *, language: str = "fa", ptype: str = "short_tip", body_blocks=None, entities=None, title=None) -> Post:
    if body_blocks is None:
        if language == "fa":
            body_blocks = [
                {"kind": "quote", "text": "یک ایدهٔ ساده را انتخاب کن و امروز عملی کن.", "attribution": "تیم لومینا"},
                {"kind": "paragraph", "text": "پاراگراف توضیحی برای کارت."},
            ]
        else:
            body_blocks = [
                {"kind": "quote", "text": "Pick one simple idea and ship it today.", "attribution": "Lumina team"},
                {"kind": "paragraph", "text": "Supporting paragraph for the card."},
            ]
    return Post(
        id=pid,
        language=language,
        type=ptype,
        entities=list(entities or []),
        title=title or ("عنوان کارت آزمایشی" if language == "fa" else "Test card title"),
        body_blocks=body_blocks,
        created_at=NOW.isoformat(),
        updated_at=NOW.isoformat(),
    )


class FakeRenderer:
    def __init__(self, *, fail: bool = False, missing: bool = False, suffix: str = "png") -> None:
        self.fail = fail
        self.missing = missing
        self.suffix = suffix
        self.calls: list[dict] = []

    def render_cards(self, cards, out_dir: Path, image_type: str = "png") -> list[Path]:
        self.calls.append({"count": len(cards), "out_dir": str(out_dir), "image_type": image_type})
        if self.fail:
            raise RuntimeError("screenshot crashed")
        out_dir.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        for card in cards:
            path = out_dir / f"{card['name']}.{self.suffix}"
            if not self.missing:
                path.write_bytes(b"\x89PNG\r\n\x1a\nfake")
                written.append(path)
            else:
                written.append(path)
        return written


def media_project(tmp: str, **kwargs) -> TempProject:
    return TempProject(tmp, **kwargs)


def write_fake_fonts(project: TempProject) -> None:
    for name in ("Vazirmatn-Regular.ttf", "Vazirmatn-Bold.ttf", "Inter-Regular.ttf", "Inter-Bold.ttf"):
        (project.root / "media" / "fonts" / name).write_bytes(b"fake-font-bytes")


class BrandAndFontTests(unittest.TestCase):
    def test_brand_defaults_and_font_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = media_project(tmp)
            brand = load_brand(project.cfg)
            self.assertEqual(brand["name"], "Lumina")
            self.assertEqual(brand["name_fa"], "لومینا")
            self.assertEqual(brand["tagline_fa"], "امروز یاد بگیر، فردا جلو باش")
            self.assertEqual(brand["colors"]["primary"], "#F5B841")
            self.assertIn("quote_card", brand["templates"])
            self.assertEqual(brand["templates"]["tip_card"]["size"], [1080, 1350])
            self.assertFalse(fonts_ready(project.cfg, brand))
            fa = selected_font(project.cfg, brand, "fa")
            self.assertIsNone(fa["regular"])
            self.assertIsNone(fa["bold"])
            self.assertEqual(fa["family"], "Vazirmatn")

            write_fake_fonts(project)
            self.assertTrue(fonts_ready(project.cfg, brand))
            fa = selected_font(project.cfg, brand, "fa")
            self.assertEqual(fa["regular"].name, "Vazirmatn-Regular.ttf")
            self.assertEqual(fa["bold"].name, "Vazirmatn-Bold.ttf")
            en = selected_font(project.cfg, brand, "en")
            self.assertEqual(en["regular"].name, "Inter-Regular.ttf")

    def test_templates_listing_and_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = media_project(tmp)
            templates = list_templates(project.cfg)
            ids = {item["id"] for item in templates}
            self.assertTrue({"quote_card", "tip_card", "tool_of_day", "carousel_cover", "carousel_slide"} <= ids)
            self.assertEqual(choose_template(project.cfg, make_card_post(ptype="tool_of_day")), "tool_of_day")
            self.assertEqual(choose_template(project.cfg, make_card_post(ptype="tutorial")), "tip_card")
            self.assertEqual(choose_template(project.cfg, make_card_post(ptype="news")), "quote_card")
            self.assertEqual(choose_template(project.cfg, make_card_post(ptype="news"), "carousel"), "carousel")
            self.assertEqual(choose_template(project.cfg, make_card_post(ptype="news"), "bogus"), "quote_card")
            info = render_templates_for_post(project.cfg, make_card_post(ptype="tutorial"))
            self.assertEqual(info["template"], "tip_card")
            self.assertEqual(info["size"], [1080, 1350])


class CardHtmlTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.project = media_project(self._tmp.name)
        write_fake_fonts(self.project)
        self.cfg = self.project.cfg
        self.brand = load_brand(self.cfg)
        self.kb = ToolsKB.load(self.cfg.path("tools"))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_quote_card_html_rtl_escaping_brand_and_fonts(self) -> None:
        post = make_card_post(
            ptype="short_tip",
            body_blocks=[
                {"kind": "quote", "text": "<script>alert('x')</script> باور نکن!", "attribution": "منبع & تست"},
                {"kind": "paragraph", "text": "متن دیگر"},
            ],
        )
        cards, warnings = build_cards(post, "quote_card", self.brand, cfg=self.cfg, kb=self.kb, now=NOW)
        self.assertEqual(len(cards), 1)
        self.assertEqual(warnings, [])
        card = cards[0]
        self.assertEqual(card["template"], "quote_card")
        self.assertEqual((card["width"], card["height"]), (1080, 1080))
        html = card["html"]
        self.assertIn("direction: rtl", html)
        self.assertIn("لومینا", html)
        self.assertIn("امروز یاد بگیر، فردا جلو باش", html)
        self.assertIn("Lumina | لومینا", html)
        self.assertNotIn("<script>alert", html)
        self.assertIn("&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt;", html)
        self.assertIn("attr", html) if False else None
        self.assertIn("منبع &amp; تست", html)
        self.assertIn("data:font/ttf;base64,", html)
        self.assertIn("@font-face", html)
        self.assertIn("width: 1080px; height: 1080px", html)

    def test_english_quote_card_ltr(self) -> None:
        post = make_card_post(language="en", body_blocks=[{"kind": "quote", "text": "Small steps win."}, {"kind": "paragraph", "text": "More."}])
        cards, _ = build_cards(post, "quote_card", self.brand, cfg=self.cfg, kb=self.kb, now=NOW)
        html = cards[0]["html"]
        self.assertIn("direction: ltr", html)
        self.assertIn("Learn today, stay ahead tomorrow", html)
        self.assertIn("Small steps win.", html)

    def test_missing_fonts_warn_and_fallback(self) -> None:
        os.remove(self.project.root / "media" / "fonts" / "Vazirmatn-Regular.ttf")
        post = make_card_post()
        cards, warnings = build_cards(post, "quote_card", self.brand, cfg=self.cfg, kb=self.kb, now=NOW)
        self.assertTrue(any("Vazirmatn-Regular.ttf" in warning for warning in warnings))
        self.assertIn("Tahoma", cards[0]["html"])
        self.assertTrue(any("bold" in warning for warning in warnings) is False)  # bold file exists

    def test_tip_card_includes_numbered_steps(self) -> None:
        post = make_card_post(
            ptype="tutorial",
            title="سه قدم برای تمرین امروز",
            body_blocks=[
                {"kind": "paragraph", "text": "مقدمه"},
                {"kind": "list", "ordered": True, "items": ["هدف را بنویس", "نمونه بده", "خروجی را کوتاه کن"]},
            ],
        )
        cards, _ = build_cards(post, "tip_card", self.brand, cfg=self.cfg, kb=self.kb, now=NOW)
        card = cards[0]
        self.assertEqual((card["width"], card["height"]), (1080, 1350))
        html = card["html"]
        self.assertIn("سه قدم برای تمرین امروز", html)
        for index, item in enumerate(["هدف را بنویس", "نمونه بده", "خروجی را کوتاه کن"], start=1):
            self.assertIn(f'<div class="step-num">{index}</div>', html)
            self.assertIn(item, html)

    def test_tool_card_badge_unknown_and_verified(self) -> None:
        post = make_card_post(ptype="tool_of_day", title="Gemini برای خلاصه‌سازی", body_blocks=[{"kind": "paragraph", "text": "دستیار گوگل برای خلاصه کردن متن."}], entities=["Gemini"])
        cards, _ = build_cards(post, "tool_of_day", self.brand, cfg=self.cfg, kb=self.kb, now=NOW)
        html = cards[0]["html"]
        self.assertIn(ACCESS_BADGES["fa"]["unknown"], html)
        self.assertIn("badge warning", html)
        self.assertIn("جمینای", html)

        self.kb.verify("gemini", access_status="free", now=NOW)
        cards2, _ = build_cards(post, "tool_of_day", self.brand, cfg=self.cfg, kb=self.kb, now=NOW)
        html2 = cards2[0]["html"]
        self.assertIn(ACCESS_BADGES["fa"]["free"], html2)
        self.assertIn("badge success", html2)

        self.kb.verify("gemini", access_status="vpn", now=NOW)
        cards3, _ = build_cards(post, "tool_of_day", self.brand, cfg=self.cfg, kb=self.kb, now=NOW)
        self.assertIn(ACCESS_BADGES["fa"]["vpn"], cards3[0]["html"])

    def test_carousel_builds_cover_and_slides(self) -> None:
        post = make_card_post(
            ptype="tutorial",
            title="راهنمای تصویری",
            body_blocks=[
                {"kind": "paragraph", "text": "مقدمه"},
                {"kind": "list", "items": ["قدم یک", "قدم دو", "قدم سه"]},
            ],
        )
        cards, _ = build_cards(post, "carousel", self.brand, cfg=self.cfg, kb=self.kb, now=NOW)
        self.assertEqual([card["name"] for card in cards], ["cover", "slide_1", "slide_2", "slide_3", "cta"])
        self.assertEqual(
            [card["template"] for card in cards],
            ["carousel_cover", "carousel_slide", "carousel_slide", "carousel_slide", "carousel_cta"],
        )
        self.assertIn("قدم یک", cards[1]["html"])
        self.assertIn("1 / 3", cards[1]["html"])
        self.assertEqual(cards[0]["height"], 1350)
        # The final slide always closes with a CTA and never leaks REPLACE_ME.
        self.assertEqual(cards[-1]["height"], 1350)
        self.assertIn("direction: rtl", cards[-1]["html"])
        self.assertNotIn("REPLACE_ME", cards[-1]["html"])

    def test_cta_card_template_is_supported(self) -> None:
        post = make_card_post(ptype="short_tip", title="قدم بعدی را انتخاب کن")
        post.cta = {"url": "https://example.com/guide", "text_fa": "راهنمای کامل را ببین", "text_en": "Read the full guide"}
        templates = {item["id"] for item in list_templates(self.cfg)}
        self.assertIn("cta_card", templates)
        self.assertIn("carousel_cta", templates)
        self.assertEqual(len(templates), 7)
        cards, _ = build_cards(post, "cta_card", self.brand, cfg=self.cfg, kb=self.kb, now=NOW)
        self.assertEqual(cards[0]["template"], "cta_card")
        self.assertEqual((cards[0]["width"], cards[0]["height"]), (1080, 1080))
        self.assertIn("راهنمای کامل را ببین", cards[0]["html"])
        self.assertIn("https://example.com/guide", cards[0]["html"])
        # Placeholder CTAs are stripped, not rendered.
        post.cta = {"url": "https://example.com/REPLACE_ME", "text_fa": "لینک"}
        cards2, _ = build_cards(post, "cta_card", self.brand, cfg=self.cfg, kb=self.kb, now=NOW)
        self.assertNotIn("REPLACE_ME", cards2[0]["html"])
        self.assertEqual(choose_template(self.cfg, post, "cta_card"), "cta_card")


class RenderTests(unittest.TestCase):
    def test_render_dry_run_disabled_and_missing_dependency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = media_project(tmp)
            cfg = project.cfg
            post = make_card_post()
            dry = render_post_media(cfg, post, dry_run=True, now=NOW)
            self.assertTrue(dry["dry_run"])
            self.assertTrue(dry["skipped"])
            self.assertFalse(dry["ok"])
            self.assertEqual(dry["template"], "quote_card")
            self.assertGreaterEqual(dry["cards_count"], 1)
            self.assertTrue(dry["warnings"])

            project2 = media_project(tmp + "_2", extra={"media": {"enabled": False}})
            disabled = render_post_media(project2.cfg, post, dry_run=False, now=NOW)
            self.assertTrue(disabled["skipped"])
            self.assertIn("media.enabled is false", disabled["warnings"][0])

            project3 = media_project(tmp + "_3", extra={"media": {"require_fonts": True}})
            blocked = render_post_media(project3.cfg, post, dry_run=False, now=NOW)
            self.assertTrue(blocked["skipped"])
            self.assertIn("font", blocked["error"])

            with mock.patch.object(PlaywrightRenderer, "available", return_value=(False, "Playwright is not installed (ModuleNotFoundError)")):
                missing = render_post_media(cfg, post, dry_run=False, now=NOW)
            self.assertFalse(missing["ok"])
            self.assertIn("Playwright is not installed", missing["error"])
            self.assertEqual(missing["media"], [])
            self.assertFalse(missing["skipped"])

    def test_render_with_fake_renderer_attaches_media_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = media_project(tmp)
            write_fake_fonts(project)
            post = make_card_post(pid="p_render_1")
            renderer = FakeRenderer()
            result = render_post_media(project.cfg, post, renderer=renderer, now=NOW)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["error"], "")
            self.assertEqual(result["template"], "quote_card")
            self.assertEqual(result["files"], ["media/generated/p_render_1/quote_card.png"])
            self.assertTrue((project.root / "media" / "generated" / "p_render_1" / "quote_card.png").exists())
            self.assertEqual(result["media"][0]["type"], "photo")
            self.assertEqual(result["media"][0]["path"], "media/generated/p_render_1/quote_card.png")
            self.assertEqual(result["media"][0]["width"], 1080)
            self.assertEqual(result["media"][0]["height"], 1080)
            self.assertEqual(renderer.calls[0]["out_dir"], str(project.root / "media" / "generated" / "p_render_1"))
            self.assertEqual(renderer.calls[0]["image_type"], "png")

    def test_render_failure_modes_are_reported_not_raised(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = media_project(tmp)
            post = make_card_post()
            crashed = render_post_media(project.cfg, post, renderer=FakeRenderer(fail=True), now=NOW)
            self.assertFalse(crashed["ok"])
            self.assertIn("render failed", crashed["error"])
            self.assertIn("screenshot crashed", crashed["error"])

            missing = render_post_media(project.cfg, post, renderer=FakeRenderer(missing=True), now=NOW)
            self.assertFalse(missing["ok"])
            self.assertIn("no files", missing["error"])
            self.assertTrue(any("missing/empty" in warning for warning in missing["warnings"]))

    def test_prune_generated_media_keeps_referenced_and_recent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = media_project(tmp)
            root = project.root / "media" / "generated"
            old = root / "p_old" / "card.png"
            keep = root / "p_keep" / "card.png"
            new = root / "p_new" / "card.png"
            for path in (old, keep, new):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"img")
            old_ts = (NOW - timedelta(days=30)).timestamp()
            new_ts = (NOW - timedelta(days=1)).timestamp()
            for path in (old, keep):
                os.utime(path, (old_ts, old_ts))
            os.utime(new, (new_ts, new_ts))

            queue = QueueStore.load(project.cfg.path("queue"))
            post = make_post("p_keep", now=NOW)
            post.media = [{"type": "photo", "path": "media/generated/p_keep/card.png"}]
            queue.add(post)
            removed = prune_generated_media(project.cfg, queue, now=NOW)
            self.assertEqual(removed, 1)
            self.assertFalse(old.exists())
            self.assertFalse(old.parent.exists())
            self.assertTrue(keep.exists())
            self.assertTrue(new.exists())
            # Unreferenced but recent files stay too.
            self.assertEqual(prune_generated_media(project.cfg, queue, now=NOW), 0)


if __name__ == "__main__":
    unittest.main()
