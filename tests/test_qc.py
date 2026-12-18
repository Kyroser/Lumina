"""Part 2 QC tests: structure, banned phrases, similarity, claims, diversity, CTA."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from bot.config import Config
from bot.models import Post, Variant
from bot.qc import (
    accept_report,
    apply_report,
    compare_similarity,
    eligible_cta_entries,
    evaluate_claims,
    evaluate_diversity,
    evaluate_grounding,
    evaluate_post,
    find_banned,
    full_text_for_similarity,
    issue_summary,
    jaccard_similarity,
    load_banned_rules,
    load_cta_config,
    needs_rewrite,
    normalize_fa,
    normalize_for_match,
    select_cta,
    tokenize,
)
from bot.queue import QueueStore
from bot.state import StateStore
from bot.tools_kb import ToolsKB

from tests.helpers import NOW, TempProject, env, make_post

CLEAN_TITLE_FA = "چطور در پانزده دقیقه یک جریان کار هوش مصنوعی بسازیم"
CLEAN_TITLE_EN = "How to build a small AI workflow in fifteen minutes"
CLEAN_BODY_FA = (
    "برای شروع، یک کار مشخص را انتخاب کن و خروجی را قدم به قدم بررسی کن. "
    "در این تمرین کوتاه قرار است یک ایمیل را با کمک دستیار هوش مصنوعی بازنویسی کنیم و نتیجه را مقایسه کنیم."
)
CLEAN_BODY_EN = (
    "Pick one concrete task and review the output step by step. In this short exercise "
    "we rewrite a short email with an AI assistant and compare the result carefully."
)


def clean_post(
    pid: str = "p_clean_1",
    *,
    language: str = "fa",
    title: str | None = None,
    body: str | None = None,
    angle: str = "",
    entities: list[str] | None = None,
    facts: list[dict] | None = None,
    hashtags: list[str] | None = None,
    source: dict | None = None,
    ptype: str = "tutorial",
) -> Post:
    if language == "fa":
        blocks = [
            {"kind": "paragraph", "text": body or CLEAN_BODY_FA},
            {"kind": "list", "items": ["هدف را در یک جمله بنویس", "نمونهٔ خروجی را بده", "خروجی را کوتاه و روشن کن"]},
        ]
        tags = ["#هوش_مصنوعی"] if hashtags is None else hashtags
        title = CLEAN_TITLE_FA if title is None else title
    else:
        blocks = [
            {"kind": "paragraph", "text": body or CLEAN_BODY_EN},
            {"kind": "list", "items": ["Write the goal in one sentence", "Show one example output", "Edit for clarity"]},
        ]
        tags = ["#AI"] if hashtags is None else hashtags
        title = CLEAN_TITLE_EN if title is None else title
    return Post(
        id=pid,
        language=language,
        type=ptype,
        angle=angle,
        entities=list(entities or []),
        title=title,
        body_blocks=blocks,
        facts=list(facts or []),
        hashtags=list(tags),
        source=dict(source or {}),
        created_at=NOW.isoformat(),
        updated_at=NOW.isoformat(),
    )


def qc_project(tmp: str, *, extra: dict | None = None) -> TempProject:
    data = {
        "content": {
            "approval": {"mode": "off"},
            "hashtags": {"min": 0, "max": 3},
            "similarity": {"threshold": 0.62, "compare_last": 30},
            "diversity": {"entity_cooldown_days": 5, "angle_cooldown_days": 30},
            "qc": {"min_score": 6.5, "rewrite_below": 7.0, "max_rewrites": 1},
        }
    }
    if extra:
        for key, value in extra.items():
            if isinstance(value, dict) and isinstance(data.get(key), dict):
                data[key] = {**data[key], **value}
            else:
                data[key] = value
    return TempProject(tmp, extra=data)


class QcBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.project = qc_project(self._tmp.name)
        self.cfg = self.project.cfg
        self.state = StateStore.load(self.cfg.path("state"))
        self.queue = QueueStore.load(self.cfg.path("queue"))
        self.kb = ToolsKB.load(self.cfg.path("tools"))
        self.rules = load_banned_rules(self.cfg)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def evaluate(self, post: Post, **kwargs):
        return evaluate_post(post, self.cfg, self.state, queue=self.queue, kb=self.kb, banned_rules=self.rules, now=NOW, **kwargs)


class ScoreTests(QcBase):
    def test_clean_post_passes_with_full_score(self) -> None:
        post = clean_post()
        report = self.evaluate(post)
        self.assertTrue(report["passed"])
        self.assertFalse(report["hard_fail"])
        self.assertEqual(report["score"], 10.0)
        self.assertEqual(report["subscores"], {
            "structure": 2.5, "clarity_style": 2.0, "originality": 2.0, "safety_claims": 2.0, "diversity": 1.5,
        })
        self.assertEqual(report["issues"], [])
        self.assertFalse(report["needs_verification"])
        self.assertEqual(report["checked_at"], NOW.isoformat())
        self.assertGreater(report["word_count"], 10)
        self.assertFalse(needs_rewrite(report, self.cfg))
        self.assertTrue(accept_report(report, self.cfg))
        self.assertEqual(issue_summary(report), "- no issues reported")

    def test_clean_english_post_passes(self) -> None:
        report = self.evaluate(clean_post(language="en", pid="p_clean_en"))
        self.assertTrue(report["passed"], report["issues"])
        self.assertEqual(report["score"], 10.0)

    def test_banned_high_phrase_blocks_even_with_high_score(self) -> None:
        post = clean_post(title="این ابزار تضمینی کار می‌کند و عالی است")
        # remove the borderline filler word from the title check by using only one banned phrase
        post.title = "این ابزار برای همه تضمینی است"
        report = self.evaluate(post)
        self.assertTrue(report["hard_fail"])
        self.assertFalse(report["passed"])
        self.assertIn("banned_phrase_high", {issue["code"] for issue in report["issues"]})
        self.assertTrue(any(hit["rule"] == "تضمینی" for hit in report["banned"]))
        self.assertTrue(needs_rewrite(report, self.cfg))
        self.assertFalse(accept_report(report, self.cfg))

    def test_banned_medium_and_low_only_reduce_score(self) -> None:
        post = clean_post(body=CLEAN_BODY_FA + " این موضوع فوق‌العاده است و به‌طور کلی می‌توان گفت مفید است.")
        report = self.evaluate(post)
        self.assertFalse(report["hard_fail"])
        self.assertLess(report["subscores"]["clarity_style"], 2.0)
        self.assertIn("banned_phrase_low", {issue["code"] for issue in report["issues"]})
        # Still likely above min_score with only low/medium hits.
        self.assertGreater(report["score"], 7.0)

    def test_banned_patterns_and_normalisation(self) -> None:
        hits = find_banned("این فوق‌العاده است!!! باور نمی‌کنی؟", self.rules)
        rules_hit = {hit["rule"] for hit in hits}
        self.assertIn("!{3,}", rules_hit)
        self.assertIn("باور نمی‌کنی", rules_hit)
        self.assertEqual(normalize_for_match("باور نمی‌کنی"), normalize_for_match("باور نمی کنی"))
        self.assertEqual(normalize_fa("۱۰۰٪ ي ك"), "100% ی ک")
        pct_hits = find_banned("این ۱۰۰٪ واقعی است", self.rules)
        self.assertTrue(any(hit["rule"] in ("100%", "۱۰۰٪") for hit in pct_hits))

    def test_structural_issues(self) -> None:
        empty = Post(id="p_empty", title="", body_blocks=[], created_at=NOW.isoformat())
        report = self.evaluate(empty)
        self.assertTrue(report["hard_fail"])
        codes = {issue["code"] for issue in report["issues"]}
        self.assertIn("empty_post", codes)
        # min hashtags is 0, so empty hashtags must not raise hashtag_count
        self.assertNotIn("hashtag_count", codes)

        short = clean_post(title="کوتاه", body="متن خیلی کوتاه است", hashtags=["#a", "#b", "#c", "#d"])
        short.body_blocks = [{"kind": "paragraph", "text": "متن خیلی کوتاه است"}]
        report2 = self.evaluate(short)
        codes2 = {issue["code"] for issue in report2["issues"]}
        self.assertIn("title_length", codes2)
        self.assertIn("too_short", codes2)
        self.assertIn("hashtag_count", codes2)
        self.assertIn("too_few_blocks", codes2)

        bad_tag = clean_post(hashtags=["bad tag", "بدون_هش"])
        report3 = self.evaluate(bad_tag)
        codes3 = {issue["code"] for issue in report3["issues"]}
        self.assertIn("invalid_hashtag", codes3)
        self.assertLess(report3["subscores"]["structure"], 2.5)

        dup = clean_post(hashtags=["#هوش", "#هوش"])
        self.assertIn("duplicate_hashtag", {issue["code"] for issue in self.evaluate(dup)["issues"]})

        bad_blocks = clean_post()
        bad_blocks.body_blocks = [{"kind": "paragraph", "text": CLEAN_BODY_FA}, {"kind": "mystery", "text": "x"}, {"kind": "list", "items": ["only one"]}]
        report4 = self.evaluate(bad_blocks)
        codes4 = {issue["code"] for issue in report4["issues"]}
        self.assertIn("invalid_block", codes4)
        self.assertLess(report4["subscores"]["structure"], 2.0)

    def test_all_caps_exclamations_and_emoji_penalties(self) -> None:
        post = clean_post(language="en", title="THIS IS A VERY LONG ALL CAPS TITLE")
        report = self.evaluate(post)
        self.assertIn("all_caps_title", {issue["code"] for issue in report["issues"]})
        self.assertLess(report["subscores"]["clarity_style"], 2.0)

        post2 = clean_post(title="خبر مهم برای امروز!", body=CLEAN_BODY_FA + " واقعا مهم است!")
        report2 = self.evaluate(post2)
        self.assertIn("too_many_exclamations", {issue["code"] for issue in report2["issues"]})

        post3 = clean_post(body=CLEAN_BODY_FA + " 😀 😀 😀 😀 😀")
        self.assertIn("too_many_emoji", {issue["code"] for issue in self.evaluate(post3)["issues"]})


class SimilarityTests(QcBase):
    def test_published_history_similarity_blocks(self) -> None:
        old = clean_post(pid="p_pub_old")
        self.state.record_published(old, "telegram", now=NOW)
        new = clean_post(pid="p_new", title="عنوان تازه و متفاوت برای همین مطلب آموزشی")
        report = self.evaluate(new)
        self.assertGreaterEqual(report["similarity"]["max"], report["threshold"])
        self.assertEqual(report["similarity"]["closest"]["id"], "p_pub_old")
        self.assertTrue(report["hard_fail"])
        self.assertIn("too_similar", {issue["code"] for issue in report["issues"]})

    def test_duplicate_title_blocks(self) -> None:
        old = clean_post(pid="p_pub_title", body=CLEAN_BODY_FA + " یک نکتهٔ دیگر دربارهٔ تمرین.")
        self.state.record_published(old, "telegram", now=NOW)
        new = clean_post(pid="p_new_title", body="متن جدید و کاملا متفاوت دربارهٔ موضوعی دیگر که شبیه قبلی نیست و تکرار نمی‌شود." * 2)
        report = self.evaluate(new)
        self.assertEqual(report["similarity"]["duplicate_title"], "p_pub_title")
        self.assertIn("duplicate_title", {issue["code"] for issue in report["issues"]})
        self.assertTrue(report["hard_fail"])

    def test_queue_and_same_run_similarity(self) -> None:
        other = make_post("p_queued_similar", body=CLEAN_BODY_FA + "\n" + "هدف را در یک جمله بنویس نمونهٔ خروجی را بده خروجی را کوتاه و روشن کن", title="عنوان دیگری برای پست صف")
        self.queue.add(other)
        new = clean_post(pid="p_new_queue", title="عنوان سوم و متفاوت برای موضوع صف")
        report = self.evaluate(new)
        self.assertTrue(report["hard_fail"])
        self.assertEqual(report["similarity"]["closest"]["origin"], "queue")

        en_other = clean_post(pid="p_en_other", language="en", title="Another English title about work")
        fresh = clean_post(pid="p_new_run", language="en", title="A fresh English title about work")
        report2 = self.evaluate(fresh, extra_texts=[full_text_for_similarity(en_other)])
        self.assertIn("too_similar", {issue["code"] for issue in report2["issues"]})

    def test_similarity_math_and_length_threshold(self) -> None:
        self.assertEqual(jaccard_similarity("hello world", "hello world"), 1.0)
        self.assertEqual(jaccard_similarity("", "anything"), 0.0)
        self.assertEqual(jaccard_similarity("alpha beta", "gamma delta"), 0.0)
        tokens = tokenize("این یک متن کوتاه است و برای تست")
        self.assertNotIn("و", tokens)
        cmp = compare_similarity("یک دو سه", "عنوان", [{"id": "a", "title": "same title here", "text": "یک دو سه"}])
        self.assertEqual(cmp["max"], 1.0)
        self.assertEqual(cmp["duplicate_title"], "")  # short titles are not compared


class GroundingTests(QcBase):
    def test_unsupported_numbers_dates_names_and_quotes_are_flagged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = TempProject(tmp).cfg
            post = make_post("p_grounding", title="گزارش تازه از OpenAI")
            post.source = {
                "url": "https://example.com/source",
                "title": "OpenAI در ۲۰۲۶ مدل GPT-5 را معرفی کرد",
                "excerpt": "شرکت OpenAI در سال ۲۰۲۶ از مدل GPT-5 رونمایی کرد و گفت این مدل سریع‌تر است.",
            }
            post.entities = ["Gemini"]
            post.body_blocks = [{
                "kind": "paragraph",
                "text": "بر اساس گزارش، ۹۰ درصد کاربران تا ۲۰۲۵ از «این نقل قول ساختگی است» استفاده می‌کنند.",
            }]
            issues, penalty = evaluate_grounding(post, cfg)
            codes = {issue["code"] for issue in issues}
            self.assertIn("unsupported_number", codes)
            self.assertIn("unsupported_date", codes)
            self.assertIn("unsupported_entity", codes)
            self.assertIn("unsupported_quote", codes)
            self.assertGreater(penalty, 0)

    def test_supported_facts_and_short_quotes_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = TempProject(tmp).cfg
            post = make_post("p_grounding_ok", title="گزارش تازه از OpenAI")
            post.source = {
                "url": "https://example.com/source",
                "title": "OpenAI در ۲۰۲۶ مدل GPT-5 را معرفی کرد",
                "excerpt": "شرکت OpenAI در سال ۲۰۲۶ از مدل GPT-5 رونمایی کرد. «مدل سریع‌تر و ارزان‌تر است» گفته شد.",
            }
            post.entities = ["OpenAI"]
            post.body_blocks = [{
                "kind": "paragraph",
                "text": "OpenAI در ۲۰۲۶ از GPT-5 رونمایی کرد و «مدل سریع‌تر و ارزان‌تر است» را اعلام کرد.",
            }]
            issues, penalty = evaluate_grounding(post, cfg)
            self.assertEqual(issues, [])
            self.assertEqual(penalty, 0)

    def test_quote_longer_than_15_words_and_no_excerpt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = TempProject(tmp).cfg
            long_quote = " ".join(["کلمه"] * 16)
            post = make_post("p_quote_long")
            post.source = {"url": "https://example.com/source", "excerpt": f"متن منبع شامل «{long_quote}» است."}
            post.body_blocks = [{"kind": "paragraph", "text": f"منبع گفت «{long_quote}»."}]
            issues, _ = evaluate_grounding(post, cfg)
            self.assertIn("quote_too_long", {issue["code"] for issue in issues})

            no_excerpt = make_post("p_no_excerpt")
            no_excerpt.source = {"url": "https://example.com/source"}
            self.assertEqual(evaluate_grounding(no_excerpt, cfg), ([], 0.0))

            disabled = TempProject(tmp + "_2", extra={"content": {"qc": {"grounding": False}}}).cfg
            self.assertEqual(evaluate_grounding(post, disabled), ([], 0.0))


class ClaimTests(QcBase):
    def test_absolute_unverified_claim_is_hard_failure(self) -> None:
        post = clean_post(
            title="قیمت ChatGPT و دسترسی آن از ایران",
            body="قیمت ChatGPT کاملاً رایگان است و بدون فیلترشکن در دسترس است. برای شروع یک کار مشخص انتخاب کن و خروجی را بررسی کن.",
            entities=["ChatGPT"],
        )
        report = self.evaluate(post)
        self.assertTrue(report["needs_verification"])
        self.assertTrue(report["hard_fail"])
        codes = {issue["code"] for issue in report["issues"]}
        self.assertTrue(codes & {"unverified_access_claim", "unverified_claim", "unverified_tool_fact"})
        self.assertLess(report["subscores"]["safety_claims"], 2.0)

    def test_hedged_unverified_claim_only_warns(self) -> None:
        post = clean_post(
            title="دسترسی به ChatGPT از ایران: چه چیزی ممکن است تغییر کند",
            body="دسترسی ChatGPT از ایران ممکن است تغییر کند؛ پیش از استفاده صفحهٔ رسمی را بررسی کن. برای شروع یک کار مشخص انتخاب کن و خروجی را بررسی کن.",
            entities=["ChatGPT"],
        )
        report = self.evaluate(post)
        self.assertTrue(report["needs_verification"])
        self.assertFalse(report["hard_fail"])
        codes = {issue["code"] for issue in report["issues"]}
        self.assertIn("hedged_unverified_claim", codes)
        self.assertGreaterEqual(report["subscores"]["safety_claims"], 1.5)
        apply_report(post, report, rewritten=1)
        self.assertEqual(post.quality["rewritten"], 1)
        self.assertIn("verify", post.editorial_note)
        self.assertEqual(post.quality["checked_at"], NOW.isoformat())

    def test_verified_fresh_tool_allows_price_and_access_statements(self) -> None:
        self.kb.verify("gemini", access_status="free", now=NOW)
        self.assertIsNotNone(self.kb.find("Gemini"))
        post = clean_post(
            title="معرفی سریع Gemini برای کارهای روزمره",
            body="دسترسی Gemini از ایران آزاد است و پلن رایگان دارد. برای شروع یک کار مشخص انتخاب کن و خروجی را بررسی کن.",
            entities=["Gemini"],
        )
        report = self.evaluate(post)
        self.assertFalse(report["needs_verification"])
        codes = {issue["code"] for issue in report["issues"]}
        self.assertFalse(codes & {"unverified_claim", "hedged_unverified_claim", "unverified_tool_fact"})
        self.assertEqual(report["subscores"]["safety_claims"], 2.0)
        self.assertTrue(report["passed"])

    def test_stale_verification_counts_as_unverified(self) -> None:
        self.kb.verify("gemini", access_status="free", now=NOW - timedelta(days=90))
        post = clean_post(
            title="معرفی سریع Gemini برای کارهای روزمره",
            body="دسترسی Gemini از ایران آزاد است و پلن رایگان دارد. برای شروع یک کار مشخص انتخاب کن و خروجی را بررسی کن.",
            entities=["Gemini"],
        )
        report = self.evaluate(post)
        self.assertTrue(report["needs_verification"])
        self.assertTrue(report["hard_fail"])
        codes = {issue["code"] for issue in report["issues"]}
        self.assertIn("unverified_claim", codes)

    def test_general_advice_without_tool_is_not_a_claim(self) -> None:
        post = clean_post(
            title="پیش از خرید اشتراک، این سه پرسش را از خودت بپرس",
            body="قیمت و پلن‌ها را قبل از پرداخت با نیاز خودت مقایسه کن و اگر لازم شد از تیم پشتیبانی بپرس. برای شروع یک کار مشخص انتخاب کن و خروجی را بررسی کن.",
        )
        report = self.evaluate(post)
        self.assertFalse(report["needs_verification"])
        self.assertEqual(report["subscores"]["safety_claims"], 2.0)

    def test_fact_validation_rules(self) -> None:
        facts_bad = [
            {"claim": "چیزی", "source": "source"},  # no source url on post
            {"claim": "", "source": "https://example.com"},  # invalid fact
            {"claim": "چیزی", "source": "wikipedia"},  # unknown source scheme
        ]
        post = clean_post(facts=facts_bad)
        issues, needs_verification, penalty = evaluate_claims(post, self.cfg, self.kb, now=NOW)
        codes = {issue["code"] for issue in issues}
        self.assertIn("missing_source_link", codes)
        self.assertIn("invalid_fact", codes)
        self.assertIn("invalid_fact_source", codes)
        self.assertGreater(penalty, 0)

        post_ok = clean_post(
            facts=[{"claim": "خبر از منبع", "source": "source"}, {"claim": "یادداشت داخلی", "source": "internal"}],
            source={"url": "https://example.com/news", "title": "News"},
        )
        issues2, _, _ = evaluate_claims(post_ok, self.cfg, self.kb, now=NOW)
        # Source-less source URL must be accepted; internal non-claim note is accepted.
        self.assertEqual(issues2, [])

        post_tools = clean_post(entities=["Gemini"], facts=[{"claim": "ویژگی خوب", "source": "tools"}])
        issues3, needs3, _ = evaluate_claims(post_tools, self.cfg, self.kb, now=NOW)
        self.assertIn("unverified_tool_fact", {issue["code"] for issue in issues3})
        self.assertTrue(needs3)

        self.kb.verify("gemini", access_status="free", now=NOW)
        issues4, needs4, _ = evaluate_claims(post_tools, self.cfg, self.kb, now=NOW)
        self.assertNotIn("unverified_tool_fact", {issue["code"] for issue in issues4})
        self.assertFalse(needs4)

        internal_claim = clean_post(
            facts=[{"claim": "قیمت این ابزار رایگان است", "source": "internal"}],
        )
        issues5, _, _ = evaluate_claims(internal_claim, self.cfg, self.kb, now=NOW)
        self.assertIn("unverified_claim", {issue["code"] for issue in issues5})


class DiversityTests(QcBase):
    def test_angle_and_entity_cooldowns(self) -> None:
        self.state.data["angle_usage"]["angle-x"] = "2026-12-15"
        self.state.data["entity_cooldowns"]["chatgpt"] = "2026-12-16"
        post = clean_post(angle="angle-x", entities=["ChatGPT"])
        issues, penalty = evaluate_diversity(post, self.cfg, self.state, self.queue, today=date(2026, 12, 17))
        codes = {issue["code"] for issue in issues}
        self.assertIn("angle_cooldown", codes)
        self.assertIn("entity_cooldown", codes)
        self.assertGreater(penalty, 1.0)

        # Old usage outside cooldown window is accepted.
        self.state.data["angle_usage"]["angle-x"] = "2026-10-01"
        issues2, _ = evaluate_diversity(post, self.cfg, self.state, self.queue, today=date(2026, 12, 17))
        self.assertNotIn("angle_cooldown", {issue["code"] for issue in issues2})

    def test_adjacent_type_and_entity_checks(self) -> None:
        self.project.reconfigure(extra={"content": {"diversity": {"adjacent_same_type": True, "adjacent_same_entity": True}}})
        self.cfg = self.project.cfg
        previous = make_post("p_prev", body="متن قبلی", title="عنوان پست قبلی", scheduled_at=(NOW + timedelta(hours=1)).isoformat())
        self.queue.add(previous)
        post = clean_post(entities=["ChatGPT"])
        issues, penalty = evaluate_diversity(post, self.cfg, self.state, self.queue, today=date(2026, 12, 17))
        codes = {issue["code"] for issue in issues}
        self.assertIn("adjacent_type", codes)  # both tutorial
        self.assertIn("adjacent_entity", codes)  # both ChatGPT
        self.assertGreater(penalty, 0.5)

    def test_diversity_lowers_score_but_can_still_pass(self) -> None:
        self.state.data["entity_cooldowns"]["chatgpt"] = "2026-12-16"
        post = clean_post(entities=["ChatGPT"])
        report = self.evaluate(post)
        self.assertIn("entity_cooldown", {issue["code"] for issue in report["issues"]})
        self.assertLess(report["subscores"]["diversity"], 1.5)
        self.assertFalse(report["hard_fail"])
        self.assertTrue(report["passed"])


class CtaTests(QcBase):
    def _write_cta(self, *, enabled: bool = True, cap: int = 1) -> None:
        path = self.cfg.path("cta")
        path.write_text(
            f"""enabled: {str(enabled).lower()}
max_per_10_posts: {cap}
entries:
  - id: good
    kind: channel
    text_fa: "برای آموزش‌های بیشتر عضو شو:"
    text_en: "Join for more guides:"
    url: "https://example.com/guide"
  - id: placeholder
    kind: channel
    text_fa: "لینک موقت"
    text_en: "placeholder"
    url: "https://t.me/REPLACE_ME"
  - id: bad-url
    text_fa: "بدون لینک"
    url: "ftp://invalid"
""",
            encoding="utf-8",
        )

    def test_placeholder_urls_are_never_selected(self) -> None:
        self._write_cta(enabled=True, cap=1)
        config = load_cta_config(self.cfg)
        self.assertTrue(config["enabled"])
        self.assertEqual(config["max_per_10_posts"], 1)
        eligible = eligible_cta_entries(self.cfg, "fa")
        self.assertEqual([entry["id"] for entry in eligible], ["good"])
        chosen = select_cta(self.cfg, self.state, self.queue, "fa")
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["id"], "good")
        self.assertNotIn("REPLACE_ME", chosen["url"])
        self.assertEqual(chosen["text_fa"], "برای آموزش‌های بیشتر عضو شو:")

    def test_disabled_cta_and_soft_cap_per_ten_posts(self) -> None:
        self._write_cta(enabled=False, cap=1)
        self.assertIsNone(select_cta(self.cfg, self.state, self.queue, "fa"))

        self._write_cta(enabled=True, cap=1)
        with_cta = clean_post(pid="p_with_cta")
        with_cta.cta = {"id": "manual", "text": "x", "url": "https://example.com/x"}
        self.queue.add(with_cta)
        self.assertIsNone(select_cta(self.cfg, self.state, self.queue, "fa"))

        # Ten newer posts without CTA push the CTA post out of the last-10 window.
        for index in range(10):
            filler = clean_post(pid=f"p_filler_{index}", title=f"عنوان پست تازه شماره {index} برای تست", body=CLEAN_BODY_FA + f" شماره {index}")
            filler.created_at = (NOW + timedelta(minutes=index + 1)).isoformat()
            self.queue.add(filler)
        chosen = select_cta(self.cfg, self.state, self.queue, "en")
        self.assertEqual(chosen["id"], "good")

        self._write_cta(enabled=True, cap=0)
        self.assertIsNone(select_cta(self.cfg, self.state, self.queue, "fa"))

    def test_missing_or_malformed_cta_file_is_disabled(self) -> None:
        self.cfg.path("cta").write_text("not: [valid", encoding="utf-8")
        config = load_cta_config(self.cfg)
        self.assertFalse(config["enabled"])
        self.assertIsNone(select_cta(self.cfg, self.state, self.queue, "fa"))

    def test_language_specific_cta_text_falls_back(self) -> None:
        self._write_cta(enabled=True, cap=1)
        path = self.cfg.path("cta")
        path.write_text(
            """enabled: true
max_per_10_posts: 2
entries:
  - id: en-only
    text_fa: "فقط فارسی"
    url: "https://example.com/fa"
  - id: both
    text_fa: "فارسی"
    text_en: "English"
    url: "https://example.com/both"
""",
            encoding="utf-8",
        )
        self.assertEqual([entry["id"] for entry in eligible_cta_entries(self.cfg, "fa")], ["en-only", "both"])
        self.assertEqual([entry["id"] for entry in eligible_cta_entries(self.cfg, "en")], ["both"])


if __name__ == "__main__":
    unittest.main()
