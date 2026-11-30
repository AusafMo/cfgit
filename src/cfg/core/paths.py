"""Dotted field paths, with `name[]` stepping into every element of a list.

`secret_fields` and `ignore_paths` name fields by dotted path. A field inside a list of
sub-documents is named with `[]` after the list's key: `endpoints[].auth.key` is `auth.key` in
every element of `endpoints`. A trailing `[]` (`aliases[]`) names the list itself. These are the
paths the secret refusal and `cfg doctor` print.

Every operation goes through `locations`: the concrete places a path names in one document, each
a tuple of dict keys and list indexes. Stripping a field, carrying its live value back on a
write, and keeping an ignored field's live value must agree on those places, or a write could
drop what history never stored.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

Location = tuple[Any, ...]


def _segments(dotted: str) -> list[tuple[str, bool]]:
    """(key, steps into each list element) per segment; a trailing `[]` names the list itself."""
    out = [(p[:-2], True) if p.endswith("[]") else (p, False) for p in dotted.split(".") if p]
    if out and out[-1][1]:
        out[-1] = (out[-1][0], False)
    return out


def locations(doc: Any, dotted: str) -> list[Location]:
    """Every place in `doc` that `dotted` names and that exists."""
    found: list[Location] = []

    def walk(node: Any, segs: list[tuple[str, bool]], at: Location) -> None:
        key, each = segs[0]
        if not isinstance(node, dict) or key not in node:
            return
        here = (*at, key)
        if len(segs) == 1:
            found.append(here)
            return
        if each:
            items = node[key]
            if isinstance(items, list):
                for i, item in enumerate(items):
                    walk(item, segs[1:], (*here, i))
            return
        walk(node[key], segs[1:], here)

    segs = _segments(dotted)
    if segs:
        walk(doc, segs, ())
    return found


def get_at(doc: Any, loc: Location) -> tuple[bool, Any]:
    cur = doc
    for step in loc:
        if isinstance(step, int):
            if not isinstance(cur, list) or step >= len(cur):
                return False, None
        elif not isinstance(cur, dict) or step not in cur:
            return False, None
        cur = cur[step]
    return True, cur


def set_at(doc: Any, loc: Location, value: Any) -> bool:
    """Set `value` at `loc`, creating missing dicts on the way but never list elements (a list
    shorter than the location means the element is gone: nothing is written). True if written."""
    cur = doc
    for i, step in enumerate(loc[:-1]):
        nxt_is_index = isinstance(loc[i + 1], int)
        if isinstance(step, int):
            if not isinstance(cur, list) or step >= len(cur):
                return False
            cur = cur[step]
            continue
        if not isinstance(cur, dict):
            return False
        if nxt_is_index:
            if not isinstance(cur.get(step), list):
                return False
        elif not isinstance(cur.get(step), dict):
            cur[step] = {}
        cur = cur[step]
    last = loc[-1]
    if isinstance(last, int):
        if not isinstance(cur, list) or last >= len(cur):
            return False
    elif not isinstance(cur, dict):
        return False
    cur[last] = value
    return True


def drop_path(doc: Any, dotted: str) -> None:
    """Remove every field `dotted` names."""
    for loc in reversed(locations(doc, dotted)):
        ok, parent = get_at(doc, loc[:-1])
        if ok and isinstance(parent, dict):
            parent.pop(loc[-1], None)


def carry_missing(target: Any, source: Any, dotted: str) -> None:
    """Where `target` has no value (missing or None) at a place `dotted` names in `source`, copy
    the source's value in: a secret stripped from history keeps its live value on a write."""
    for loc in locations(source, dotted):
        _, value = get_at(source, loc)
        if value is None:
            continue
        present, current = get_at(target, loc)
        if not present or current is None:
            set_at(target, loc, deepcopy(value))
