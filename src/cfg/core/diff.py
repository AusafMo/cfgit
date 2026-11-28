# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Small structured diff helper."""
from __future__ import annotations

import json
from typing import Any

from cfg.core.codec import canonical_datetime, encode_extended_json, value_kind


def diff_values(before: Any, after: Any, path: str = "") -> list[dict[str, Any]]:
    if before == after:
        return []
    if value_kind(before) == value_kind(after) == "datetime" and canonical_datetime(before) == canonical_datetime(after):
        return []  # naive (as Mongo returns them) vs aware UTC: the same instant, as hashing sees it
    if isinstance(before, dict) and isinstance(after, dict):
        changes: list[dict[str, Any]] = []
        keys = sorted(set(before) | set(after))
        for key in keys:
            child_path = f"{path}.{key}" if path else str(key)
            if key not in before:
                changes.append({"path": child_path, "op": "add", "before": None, "after": after[key]})
            elif key not in after:
                changes.append({"path": child_path, "op": "remove", "before": before[key], "after": None})
            else:
                changes.extend(diff_values(before[key], after[key], child_path))
        return changes
    change: dict[str, Any] = {"path": path or "$", "op": "change", "before": before, "after": after}
    before_kind, after_kind = value_kind(before), value_kind(after)
    if before_kind != after_kind and not {before_kind, after_kind} <= {"number"}:
        change["type_change"] = f"{before_kind} -> {after_kind}"
    return [change]


def format_diff(changes: list[dict[str, Any]]) -> str:
    if not changes:
        return "no changes"
    lines: list[str] = []
    for change in changes:
        type_note = f" ({change['type_change']})" if change.get("type_change") else ""
        lines.append(f"{change['op']} {change['path']}{type_note}")
        if change["op"] != "add":
            lines.append(f"  before: {_short(change['before'])}")
        if change["op"] != "remove":
            lines.append(f"  after:  {_short(change['after'])}")
    return "\n".join(lines)


def _short(value: Any, limit: int = 240) -> str:
    # Extended JSON, not repr: `{"$date": "..."}` rather than `datetime.datetime(...)`
    text = json.dumps(encode_extended_json(value), default=str, ensure_ascii=False)
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text
