"""Three-way JSON merge used as a git merge driver for state/queue files.

GitHub workflows run concurrently, and ``data/state.json`` / ``data/queue.json``
are updated by more than one workflow (publish, content, commands, reports).
When two runs touch the same JSON file, a normal text rebase conflicts even
though both changes are valid. This module merges the JSON structure instead:

  * dicts are merged key by key,
  * lists of objects with an ``id`` are merged by id (queue posts,
    published_history, proposed_angles),
  * additive event/owner lists are combined and de-duplicated,
  * counter trees (stats, quota, daily, platform_usage, variety_log) sum their
    deltas relative to the common base,
  * conflicting scalar fields prefer the object with the newer ``updated_at``
    (older timestamps win for timestamp fields),
  * platform ``status`` conflicts use a status precedence so a published post
    is never reverted to queued.

Run manually as:
  python -m bot.jsonmerge BASE OURS THEIRS [MARKER_SIZE PATH]

The merged result is written to OURS, matching git's merge-driver contract.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

ADDITIVE_ROOTS = {
    "stats",
    "quota",
    "daily",
    "platform_usage",
    "variety_log",
}
MAX_NUMBER_KEYS = {"schema_version", "admin_offset", "priority"}
MAX_STRING_KEYS = {
    "updated_at",
    "created_at",
    "first_run_at",
    "last_publish_at",
    "last_collect_at",
    "last_healthcheck_at",
    "last_report_at",
    "published_at",
    "verified_at",
    "checked_at",
    "last_ok_at",
    "paused_at",
    "approved_at",
}
STATUS_RANK = {
    "queued": 0,
    "needs_image": 1,
    "awaiting_approval": 1,
    "assisted": 2,
    "failed": 3,
    "skipped": 4,
    "published": 5,
}


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _prefers_theirs(ours: dict[str, Any], theirs: dict[str, Any]) -> bool:
    """Pick the newer snapshot when two dicts disagree on a scalar field."""
    left = str(ours.get("updated_at") or ours.get("at") or ours.get("checked_at") or "")
    right = str(theirs.get("updated_at") or theirs.get("at") or theirs.get("checked_at") or "")
    if left and right:
        return right >= left
    return True


def _choose_scalar(base: Any, ours: Any, theirs: Any, path: tuple[Any, ...], prefer_theirs: bool) -> Any:
    key = str(path[-1]) if path else ""
    if key == "status" and isinstance(ours, str) and isinstance(theirs, str):
        if ours in STATUS_RANK and theirs in STATUS_RANK and ours != theirs:
            return ours if STATUS_RANK[ours] > STATUS_RANK[theirs] else theirs
    if (key in MAX_STRING_KEYS or key.endswith("_at")) and isinstance(ours, str) and isinstance(theirs, str):
        return max(ours, theirs)
    if _is_number(ours) and _is_number(theirs):
        # Counter deltas: base + (ours - base) + (theirs - base).
        if path and path[0] in ADDITIVE_ROOTS:
            if _is_number(base):
                merged = ours + theirs - base
            else:
                merged = ours + theirs
            if isinstance(ours, int) and isinstance(theirs, int):
                return int(round(merged))
            return merged
        if key in MAX_NUMBER_KEYS:
            return max(ours, theirs)
    return theirs if prefer_theirs else ours


def _merge_lists(base: list[Any], ours: list[Any], theirs: list[Any], path: tuple[Any, ...], prefer_theirs: bool) -> list[Any]:
    base_list = base if isinstance(base, list) else []

    id_key = None
    for candidate in ("id", "command_id"):
        if any(isinstance(item, dict) and item.get(candidate) for item in ours + theirs):
            id_key = candidate
            break
    if id_key is not None:
        base_map = {
            str(item[id_key]): item
            for item in base_list
            if isinstance(item, dict) and item.get(id_key) is not None
        }
        ours_map = {
            str(item[id_key]): item
            for item in ours
            if isinstance(item, dict) and item.get(id_key) is not None
        }
        theirs_map = {
            str(item[id_key]): item
            for item in theirs
            if isinstance(item, dict) and item.get(id_key) is not None
        }
        order: list[str] = []
        for item in ours + theirs + base_list:
            if isinstance(item, dict) and item.get(id_key) is not None:
                key = str(item[id_key])
                if key not in order:
                    order.append(key)
        merged: list[Any] = []
        for key in order:
            in_ours = key in ours_map
            in_theirs = key in theirs_map
            if in_ours and in_theirs:
                merged.append(
                    merge_json(
                        base_map.get(key, {}),
                        ours_map[key],
                        theirs_map[key],
                        path + (key,),
                        _prefers_theirs(ours_map[key], theirs_map[key]),
                    )
                )
            elif in_ours:
                if key in base_map and _canonical(base_map[key]) == _canonical(ours_map[key]):
                    continue  # unchanged here, deleted on the other side
                merged.append(ours_map[key])
            elif in_theirs:
                if key in base_map and _canonical(base_map[key]) == _canonical(theirs_map[key]):
                    continue
                merged.append(theirs_map[key])
        return merged

    # Lists without ids: combine unique values, keeping ours order first.
    merged = []
    seen: set[str] = set()
    for item in list(ours) + list(theirs):
        marker = _canonical(item)
        if marker not in seen:
            seen.add(marker)
            merged.append(item)
    return merged


def merge_json(base: Any, ours: Any, theirs: Any, path: tuple[Any, ...] = (), prefer_theirs: bool = True) -> Any:
    """Three-way merge; ``ours`` is the current branch, ``theirs`` the replayed/local side."""
    if ours == theirs:
        return ours
    if base == ours:
        return theirs
    if base == theirs:
        return ours

    if isinstance(ours, dict) and isinstance(theirs, dict):
        base_dict = base if isinstance(base, dict) else {}
        prefer = _prefers_theirs(ours, theirs)
        merged: dict[str, Any] = {}
        keys: list[str] = []
        for key in list(ours.keys()) + list(theirs.keys()):
            if key not in keys:
                keys.append(key)
        for key in keys:
            in_ours = key in ours
            in_theirs = key in theirs
            if in_ours and in_theirs:
                merged[key] = merge_json(
                    base_dict.get(key), ours[key], theirs[key], path + (key,), prefer
                )
            elif in_ours:
                if key in base_dict and base_dict[key] == ours[key]:
                    continue  # unchanged here, deleted on the other side
                merged[key] = ours[key]
            else:
                if key in base_dict and base_dict[key] == theirs[key]:
                    continue  # unchanged on the other side, deleted here
                merged[key] = theirs[key]
        return merged

    if isinstance(ours, list) and isinstance(theirs, list):
        return _merge_lists(base if isinstance(base, list) else [], ours, theirs, path, prefer_theirs)

    return _choose_scalar(base, ours, theirs, path, prefer_theirs)


def _read_json(path: str) -> Any:
    text = Path(path).read_text(encoding="utf-8")
    if not text.strip():
        return {}
    return json.loads(text)


def merge_files(base_path: str, ours_path: str, theirs_path: str, *, path_hint: str = "") -> Any:
    """Merge three files and write the result atomically to ``ours_path``."""
    base = _read_json(base_path)
    ours = _read_json(ours_path)
    theirs = _read_json(theirs_path)
    merged = merge_json(base, ours, theirs)
    target = Path(ours_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".merge", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(merged, handle, ensure_ascii=False, indent=2, sort_keys=False)
            handle.write("\n")
        os.replace(tmp_name, target)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return merged


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 3:
        sys.stderr.write("usage: python -m bot.jsonmerge BASE OURS THEIRS [MARKER_SIZE PATH]\n")
        return 2
    base_path, ours_path, theirs_path = args[0], args[1], args[2]
    path_hint = args[4] if len(args) > 4 else ""
    try:
        merge_files(base_path, ours_path, theirs_path, path_hint=path_hint)
    except Exception as exc:  # noqa: BLE001 - git expects a non-zero exit to mark a conflict
        sys.stderr.write(f"lumina-json merge failed for {path_hint or ours_path}: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
