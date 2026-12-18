"""Part 2 source collection tests (offline; fake HTTP session + XML fixtures)."""

from __future__ import annotations

import json
import tempfile
import unittest
from email.utils import format_datetime
from datetime import timedelta

import requests

from bot.config import Config
from bot.content import run_collect
from bot.sources import (
    SourceItem,
    _parse_stdlib,
    collect_sources,
    fetch_feed,
    parse_feed_bytes,
    parse_published,
)
from bot.state import StateStore

from tests.helpers import NOW, TempProject


class FakeResponse:
    def __init__(self, status_code: int = 200, text: str = "", *, json_data=None, content: bytes | None = None) -> None:
        self.status_code = status_code
        self.text = text
        self.json_data = json_data
        self.content = content if content is not None else text.encode("utf-8")

    def json(self):
        if self.json_data is not None:
            return self.json_data
        return json.loads(self.text)


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        value = self.routes.get(url)
        if isinstance(value, Exception):
            raise value
        if value is None:
            return FakeResponse(404, "not found")
        return value

    def post(self, url, **kwargs):  # pragma: no cover - sources never POST
        raise AssertionError("sources must never POST")


RSS_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <title>Example Feed</title>
    <item>
      <title>{title}</title>
      <link>{link}</link>
      <guid>{guid}</guid>
      <pubDate>{pubdate}</pubDate>
      <description><![CDATA[<p>Summary &amp; <b>bold</b> text</p>]]></description>
      <content:encoded><![CDATA[<p>Full body for the article.</p>]]></content:encoded>
    </item>
  </channel>
</rss>
"""

ATOM_FEED = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Atom Example</title>
  <entry>
    <title>Atom Entry Title</title>
    <id>urn:example:atom:1</id>
    <link rel="alternate" href="https://example.com/atom-entry" />
    <updated>2026-12-17T08:00:00Z</updated>
    <summary>Atom summary text</summary>
  </entry>
</feed>
"""


def _rss_item(title: str, link: str, pubdate, guid: str = "") -> str:
    return RSS_TEMPLATE.format(title=title, link=link, guid=guid or link, pubdate=pubdate)


def _rss(*items: str) -> str:
    joined = "\n".join(items)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>'
        + joined
        + "</channel></rss>"
    )


def _item(title: str, link: str, pubdate: str, guid: str = "") -> str:
    return (
        f"<item><title>{title}</title><link>{link}</link><guid>{guid or link}</guid>"
        f"<pubDate>{pubdate}</pubDate><description><![CDATA[<p>Summary &amp; <b>bold</b></p>]]></description>"
        f"<content:encoded><![CDATA[<p>Full body for the article.</p>]]></content:encoded></item>"
    )


def _source_project(tmp: str, *, extra: dict | None = None) -> TempProject:
    data = {
        "sources": {
            "enabled": True,
            "fetch_timeout_seconds": 5,
            "max_items_per_feed": 5,
            "max_items_per_run": 10,
            "max_age_hours": 72,
            "extract_full_text": False,
            "feeds": [
                {"name": "feed-a", "url": "https://a.example/rss", "language": "en", "weight": 1.0, "enabled": True},
                {"name": "feed-b", "url": "https://b.example/rss", "language": "fa", "weight": 0.5, "enabled": True},
                {"name": "off", "url": "https://off.example/rss", "language": "en", "weight": 1.0, "enabled": False},
            ],
        }
    }
    if extra:
        for key, value in extra.items():
            if isinstance(value, dict) and isinstance(data.get(key), dict):
                data[key] = {**data[key], **value}
            else:
                data[key] = value
    return TempProject(tmp, extra=data)


class ParserTests(unittest.TestCase):
    def test_stdlib_rss_and_atom_parsing(self) -> None:
        fresh = format_datetime(NOW - timedelta(hours=2))
        rss = _rss(_item("Fresh <b>Title</b>", "https://a.example/1?utm_source=x", fresh, "guid-1"))
        node = _parse_stdlib(rss.encode("utf-8"), {"name": "a"})[0]
        self.assertEqual(node["title"], "Fresh Title")
        self.assertEqual(node["link"], "https://a.example/1?utm_source=x")
        self.assertEqual(node["guid"], "guid-1")
        self.assertTrue(node["published"])
        self.assertIn("bold", node["summary"])

        atom = _parse_stdlib(ATOM_FEED.encode("utf-8"), {"name": "b"})
        self.assertEqual(len(atom), 1)
        self.assertEqual(atom[0]["title"], "Atom Entry Title")
        self.assertEqual(atom[0]["link"], "https://example.com/atom-entry")
        self.assertEqual(atom[0]["summary"], "Atom summary text")

        # parse_feed_bytes works with feedparser when installed and falls back otherwise.
        items = parse_feed_bytes(ATOM_FEED.encode("utf-8"), {"name": "b"})
        self.assertEqual(items[0]["title"], "Atom Entry Title")

    def test_parse_published_formats(self) -> None:
        stamp = parse_published("Thu, 17 Dec 2026 10:00:00 GMT")
        self.assertEqual(stamp, "2026-12-17T10:00:00+00:00")
        self.assertEqual(parse_published("not-a-date"), "")
        self.assertEqual(parse_published(""), "")


class FetchTests(unittest.TestCase):
    def test_fetch_feed_filters_age_cleans_html_and_sorts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = _source_project(tmp)
            fresh = format_datetime(NOW - timedelta(hours=2))
            newer = format_datetime(NOW - timedelta(hours=1))
            old = format_datetime(NOW - timedelta(hours=100))
            body = _rss(
                _item("Old item", "https://a.example/old", old),
                _item("Fresh &amp; bold", "https://a.example/fresh", fresh),
                _item("Newest item", "https://a.example/newest", newer),
                _item("Undated item", "https://a.example/undated", ""),
            )
            session = FakeSession({"https://a.example/rss": FakeResponse(200, body)})
            feed = {"name": "feed-a", "url": "https://a.example/rss", "language": "en", "weight": 1.0}
            items, result = fetch_feed(feed, project.cfg, session=session, now=NOW)
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["items"], 3)
            titles = [item.title for item in items]
            self.assertEqual(titles, ["Newest item", "Fresh & bold", "Undated item"])
            first = items[0]
            self.assertEqual(first.source, "feed-a")
            self.assertEqual(first.language, "en")
            self.assertTrue(first.url.startswith("https://a.example/"))
            self.assertIsInstance(first, SourceItem)
            self.assertIn("Full body", first.content)
            self.assertEqual(first.publisher, "Feed A")
            self.assertTrue(first.id.startswith("feed-a:"))
            self.assertEqual(len(session.calls), 1)
            self.assertEqual(session.calls[0][1]["timeout"], 5.0)

    def test_fetch_feed_error_classification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = _source_project(tmp)
            feed = {"name": "feed-a", "url": "https://a.example/rss", "language": "en", "weight": 1.0}

            for status, expected in ((500, "failed"), (403, "blocked"), (451, "blocked")):
                session = FakeSession({"https://a.example/rss": FakeResponse(status, "nope")})
                items, result = fetch_feed(feed, project.cfg, session=session, now=NOW)
                self.assertEqual(items, [])
                self.assertEqual(result["status"], expected)
                self.assertIn(str(status), result["error"])

            session = FakeSession({"https://a.example/rss": requests.ConnectionError("dns down")})
            _, result = fetch_feed(feed, project.cfg, session=session, now=NOW)
            self.assertEqual(result["status"], "failed")
            self.assertIn("network error", result["error"])

            session = FakeSession({"https://a.example/rss": FakeResponse(200, "this is not xml")})
            _, result = fetch_feed(feed, project.cfg, session=session, now=NOW)
            self.assertEqual(result["status"], "failed")
            self.assertIn("parse error", result["error"])

            session = FakeSession({"https://a.example/rss": FakeResponse(200, "")})
            _, result = fetch_feed(feed, project.cfg, session=session, now=NOW)
            self.assertEqual(result["status"], "failed")
            self.assertIn("empty", result["error"])

            bad_feed = {"name": "feed-a", "url": "ftp://bad", "language": "en", "weight": 1.0}
            _, result = fetch_feed(bad_feed, project.cfg, session=FakeSession({}), now=NOW)
            self.assertEqual(result["status"], "failed")
            self.assertIn("valid name/url", result["error"])

    def test_fetch_feed_caps_items_per_feed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = _source_project(tmp, extra={"sources": {"feeds": [
                {"name": "feed-a", "url": "https://a.example/rss", "language": "en", "weight": 1.0, "enabled": True}
            ], "max_items_per_feed": 2}})
            pub = format_datetime(NOW - timedelta(minutes=30))
            body = _rss(*[_item(f"Item {index}", f"https://a.example/{index}", pub) for index in range(5)])
            session = FakeSession({"https://a.example/rss": FakeResponse(200, body)})
            items, result = fetch_feed({"name": "feed-a", "url": "https://a.example/rss", "language": "en", "weight": 1.0}, project.cfg, session=session, now=NOW)
            self.assertEqual(len(items), 2)
            self.assertEqual(result["items"], 2)


class CollectTests(unittest.TestCase):
    def test_collect_dedupes_records_health_and_marks_seen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = _source_project(tmp)
            pub = format_datetime(NOW - timedelta(hours=1))
            body_a = _rss(
                _item("Shared story", "https://news.example/shared?utm_source=a", pub),
                _item("Only A", "https://news.example/a", pub),
            )
            body_b = _rss(_item("Shared story duplicate", "https://news.example/shared?utm_source=b", pub))
            session = FakeSession({
                "https://a.example/rss": FakeResponse(200, body_a),
                "https://b.example/rss": FakeResponse(200, body_b),
            })
            state = StateStore.load(project.cfg.path("state"))
            summary = collect_sources(project.cfg, state, now=NOW, session=session)
            self.assertFalse(summary.skipped)
            self.assertEqual(summary.ok_count, 2)
            self.assertEqual(len(summary.items), 2)  # duplicate URL collapsed
            # Higher-weight feed wins the shared URL.
            shared = [item for item in summary.items if "shared" in item.url][0]
            self.assertEqual(shared.source, "feed-a")
            self.assertTrue(all(item.source != "off" for item in summary.items))
            self.assertEqual(len(summary.new_items), 2)
            self.assertEqual(len(state.data["sources_daily"][summary.day]["details"]), 2)
            self.assertEqual(state.data["sources_health"]["feed-a"]["status"], "ok")
            self.assertEqual(summary.counts()["ok"], 2)
            self.assertTrue(any("[ok] feed-a" in line for line in summary.lines()))

            for item in summary.items:
                state.mark_seen(item.source, item.id.split(":", 1)[-1], item.url, NOW)
            again = collect_sources(project.cfg, state, now=NOW, session=session)
            self.assertEqual(len(again.items), 2)
            self.assertEqual(len(again.new_items), 0)

            # Failure of one feed must not stop the other; status recorded.
            session_bad = FakeSession({
                "https://a.example/rss": FakeResponse(403, "blocked by cloudflare"),
                "https://b.example/rss": FakeResponse(200, body_b),
            })
            state2 = StateStore.load(project.cfg.path("state"))
            summary2 = collect_sources(project.cfg, state2, now=NOW, session=session_bad)
            self.assertEqual(summary2.ok_count, 1)
            self.assertEqual(summary2.results[0]["status"], "blocked")
            self.assertEqual(state2.data["sources_health"]["feed-a"]["status"], "blocked")
            self.assertEqual(state2.data["sources_daily"][summary2.day]["blocked"], 1)

    def test_collect_dry_run_with_session_does_not_record_health(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = _source_project(tmp)
            pub = format_datetime(NOW - timedelta(hours=1))
            body = _rss(_item("Fresh", "https://a.example/1", pub))
            session = FakeSession({"https://a.example/rss": FakeResponse(200, body), "https://b.example/rss": FakeResponse(404, "no")})
            state = StateStore.load(project.cfg.path("state"))
            summary = collect_sources(project.cfg, state, now=NOW, session=session, dry_run=True)
            self.assertEqual(len(summary.items), 1)
            self.assertEqual(state.data["sources_daily"], {})
            self.assertEqual(state.data["sources_health"], {})
            self.assertEqual(state.data["seen"], {})
            self.assertEqual(state.data["stats"]["collected"], 0)
            # No session + dry-run = no network call at all.
            session2 = FakeSession({})
            state2 = StateStore.load(project.cfg.path("state"))
            skipped = collect_sources(project.cfg, state2, now=NOW, session=None, dry_run=True)
            self.assertTrue(skipped.skipped)
            self.assertEqual(len(skipped.results), 2)
            self.assertTrue(all(result["status"] == "skipped" for result in skipped.results))
            self.assertEqual(session2.calls, [])

    def test_collect_skips_when_disabled_or_no_feeds_and_filters_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            disabled = TempProject(tmp, extra={"sources": {"enabled": False}})
            state = StateStore.load(disabled.cfg.path("state"))
            summary = collect_sources(disabled.cfg, state, now=NOW, session=FakeSession({}))
            self.assertTrue(summary.skipped)

        with tempfile.TemporaryDirectory() as tmp:
            project = _source_project(tmp)
            pub = format_datetime(NOW - timedelta(hours=1))
            session = FakeSession({
                "https://a.example/rss": FakeResponse(200, _rss(_item("A", "https://a.example/1", pub))),
                "https://b.example/rss": FakeResponse(200, _rss(_item("B", "https://b.example/1", pub))),
            })
            state = StateStore.load(project.cfg.path("state"))
            summary = collect_sources(project.cfg, state, now=NOW, session=session, feed_names=["feed-b"])
            self.assertEqual(len(summary.results), 1)
            self.assertEqual(summary.results[0]["source"], "feed-b")
            self.assertEqual([item.source for item in summary.items], ["feed-b"])

            limited = collect_sources(project.cfg, StateStore.load(project.cfg.path("state")), now=NOW, session=session, limit=1)
            self.assertEqual(len(limited.items), 1)

    def test_extract_full_text_missing_dependency_is_best_effort(self) -> None:
        import sys
        with tempfile.TemporaryDirectory() as tmp:
            project = _source_project(tmp, extra={"sources": {"extract_full_text": True, "max_extract_per_feed": 1}})
            pub = format_datetime(NOW - timedelta(hours=1))
            body = _rss(_item("Short summary item", "https://a.example/1", pub))
            session = FakeSession({
                "https://a.example/rss": FakeResponse(200, body),
                "https://a.example/1": FakeResponse(200, "article html"),
            })
            saved = sys.modules.get("trafilatura")
            sys.modules["trafilatura"] = None  # force ImportError inside optional import
            try:
                items, result = fetch_feed({"name": "feed-a", "url": "https://a.example/rss", "language": "en", "weight": 1.0}, project.cfg, session=session, now=NOW)
            finally:
                if saved is None:
                    sys.modules.pop("trafilatura", None)
                else:
                    sys.modules["trafilatura"] = saved
            self.assertEqual(result["status"], "ok")
            self.assertEqual(len(items), 1)
            self.assertEqual(len(session.calls), 1)  # article URL was never fetched
            self.assertIn("Summary", items[0].summary)

    def test_run_collect_saves_state_only_when_live(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = _source_project(tmp)
            pub = format_datetime(NOW - timedelta(hours=1))
            session = FakeSession({"https://a.example/rss": FakeResponse(200, _rss(_item("A", "https://a.example/1", pub)))})
            dry = run_collect(project.cfg, now=NOW, session=None, dry_run=True)
            self.assertTrue(dry.skipped)
            self.assertFalse(project.cfg.path("state").exists())
            # An injected session lets tests preview parsing without saving state.
            dry_preview = run_collect(project.cfg, now=NOW, session=session, dry_run=True)
            self.assertEqual(len(dry_preview.items), 1)
            self.assertFalse(project.cfg.path("state").exists())

            live = run_collect(project.cfg, now=NOW, session=session, dry_run=False)
            self.assertFalse(live.skipped)
            self.assertTrue(project.cfg.path("state").exists())
            saved = json.loads(project.cfg.path("state").read_text(encoding="utf-8"))
            self.assertIn(live.day, saved["sources_daily"])


if __name__ == "__main__":
    unittest.main()
