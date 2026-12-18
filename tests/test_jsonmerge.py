"""Tests for the three-way JSON merge driver used by workflows."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bot.jsonmerge import main, merge_json
from tests.helpers import PROJECT_ROOT


class MergeJsonTests(unittest.TestCase):
    def test_one_side_unchanged_takes_other(self) -> None:
        base = {"a": 1, "list": [1, 2]}
        ours = {"a": 2, "list": [1, 2]}
        theirs = {"a": 1, "list": [1, 2, 3]}
        self.assertEqual(merge_json(base, ours, theirs), {"a": 2, "list": [1, 2, 3]})

    def test_counters_sum_deltas_from_base(self) -> None:
        base = {"stats": {"published": 2, "generated": 1}, "daily": {"2026-12-18": {"published": {"telegram": 1}}}}
        ours = {"stats": {"published": 3, "generated": 1}, "daily": {"2026-12-18": {"published": {"telegram": 2}}}}
        theirs = {"stats": {"published": 2, "generated": 3}, "daily": {"2026-12-18": {"published": {"telegram": 1, "bale": 1}}}}
        merged = merge_json(base, ours, theirs)
        self.assertEqual(merged["stats"], {"published": 3, "generated": 3})
        self.assertEqual(merged["daily"]["2026-12-18"]["published"], {"telegram": 2, "bale": 1})

    def test_queue_posts_merge_by_id_and_keep_newest_publish(self) -> None:
        base_post = {"id": "p1", "updated_at": "2026-12-18T10:00:00+00:00", "variants": {"telegram": {"status": "queued"}}}
        ours_post = {
            "id": "p1",
            "updated_at": "2026-12-18T10:05:00+00:00",
            "variants": {"telegram": {"status": "published", "external_id": "42"}},
        }
        theirs_post = {
            "id": "p1",
            "updated_at": "2026-12-18T10:06:00+00:00",
            "variants": {"telegram": {"status": "queued"}},
        }
        base = {"posts": [base_post]}
        ours = {"posts": [ours_post]}
        theirs = {
            "posts": [
                theirs_post,
                {"id": "p2", "updated_at": "2026-12-18T10:06:00+00:00", "variants": {}},
            ]
        }
        merged = merge_json(base, ours, theirs)
        ids = [post["id"] for post in merged["posts"]]
        self.assertEqual(ids, ["p1", "p2"])
        self.assertEqual(merged["posts"][0]["variants"]["telegram"]["status"], "published")
        self.assertEqual(merged["posts"][0]["variants"]["telegram"]["external_id"], "42")

    def test_lists_without_id_union_and_dedupe(self) -> None:
        base = {"events": [{"at": "t1", "kind": "a"}]}
        ours = {"events": [{"at": "t1", "kind": "a"}, {"at": "t2", "kind": "b"}]}
        theirs = {"events": [{"at": "t1", "kind": "a"}, {"at": "t3", "kind": "c"}]}
        merged = merge_json(base, ours, theirs)
        self.assertEqual([e["at"] for e in merged["events"]], ["t1", "t2", "t3"])

    def test_newer_updated_at_wins_scalar_conflict(self) -> None:
        base = {"updated_at": "2026-12-18T10:00:00+00:00", "note": "old"}
        ours = {"updated_at": "2026-12-18T10:01:00+00:00", "note": "from-remote"}
        theirs = {"updated_at": "2026-12-18T10:09:00+00:00", "note": "from-local"}
        merged = merge_json(base, ours, theirs)
        self.assertEqual(merged["note"], "from-local")
        self.assertEqual(merged["updated_at"], "2026-12-18T10:09:00+00:00")

    def test_state_union_owner_inputs_and_proposed_angles(self) -> None:
        base = {"owner_inputs": [], "proposed_angles": [], "schema_version": 4}
        ours = {
            "owner_inputs": [{"at": "t1", "kind": "idea", "text": "a", "post_id": "p1"}],
            "proposed_angles": [{"id": "a1", "label": "one"}],
            "schema_version": 4,
        }
        theirs = {
            "owner_inputs": [{"at": "t2", "kind": "test", "text": "b", "post_id": "p2"}],
            "proposed_angles": [{"id": "a2", "label": "two"}],
            "schema_version": 4,
        }
        merged = merge_json(base, ours, theirs)
        self.assertEqual([item["post_id"] for item in merged["owner_inputs"]], ["p1", "p2"])
        self.assertEqual([item["id"] for item in merged["proposed_angles"]], ["a1", "a2"])

    def test_cli_merge_driver_writes_ours_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "base.json").write_text(json.dumps({"stats": {"published": 1}}), encoding="utf-8")
            (d / "ours.json").write_text(json.dumps({"stats": {"published": 2}}), encoding="utf-8")
            (d / "theirs.json").write_text(json.dumps({"stats": {"published": 1, "generated": 1}}), encoding="utf-8")
            code = main([str(d / "base.json"), str(d / "ours.json"), str(d / "theirs.json"), "7", "data/state.json"])
            self.assertEqual(code, 0)
            merged = json.loads((d / "ours.json").read_text(encoding="utf-8"))
            self.assertEqual(merged["stats"], {"published": 2, "generated": 1})

    def test_cli_fails_on_bad_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "base.json").write_text("{}", encoding="utf-8")
            (d / "ours.json").write_text("not json", encoding="utf-8")
            (d / "theirs.json").write_text("{}", encoding="utf-8")
            self.assertEqual(main([str(d / "base.json"), str(d / "ours.json"), str(d / "theirs.json")]), 1)

    def test_gitattributes_marks_state_and_queue(self) -> None:
        text = (PROJECT_ROOT / ".gitattributes").read_text(encoding="utf-8")
        self.assertIn("data/state.json merge=lumina-json", text)
        self.assertIn("data/queue.json merge=lumina-json", text)


if __name__ == "__main__":
    unittest.main()
