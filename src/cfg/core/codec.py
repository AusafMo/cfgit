# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Extended-JSON codec for documents that leave cfgit as JSON and come back.

Plain JSON has no datetime/decimal/ObjectId, so a doc that round-trips through a file
(`cfg export` -> `import --from`, `cfg edit`, a hand-built `--bulk-from` payload) loses those
types unless they are tagged. Outbound docs are tagged in MongoDB Extended JSON
(`{"$date": ...}`, `{"$numberDecimal": ...}`, `{"$oid": ...}`); inbound docs are decoded at
every depth. Only explicit wrappers are decoded: plain ISO strings stay strings, and the
type guard (`type_losses`) catches them when they would overwrite a richer live type.

Core stays driver-free: types that need a driver or a store that can hold them (ObjectId,
Decimal128, Binary, UUID) are built through `hooks` supplied by the adapter; without a hook
(e.g. Postgres jsonb) the wrapper is left as-is.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable
import uuid

Hooks = dict[str, Callable[[Any], Any]]

# types plain JSON cannot carry; hashing renders them via str(), so losing one is invisible
_RICH_KINDS = {"datetime", "decimal", "objectid", "bytes", "uuid"}


def decode_extended_json(value: Any, hooks: Hooks | None = None) -> Any:
    if isinstance(value, dict):
        wrapped = _decode_wrapper(value, hooks or {})
        if wrapped is not _NOT_WRAPPER:
            return wrapped
        return {k: decode_extended_json(v, hooks) for k, v in value.items()}
    if isinstance(value, list):
        return [decode_extended_json(v, hooks) for v in value]
    return value


def encode_extended_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): encode_extended_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [encode_extended_json(v) for v in value]
    if isinstance(value, datetime):
        return {"$date": canonical_datetime(value)}
    kind = value_kind(value)
    if kind == "decimal":
        return {"$numberDecimal": str(value)}
    if kind == "objectid":
        return {"$oid": str(value)}
    if kind == "bytes":
        subtype = getattr(value, "subtype", 0)
        return {"$binary": {"base64": base64.b64encode(bytes(value)).decode("ascii"), "subType": f"{subtype:02x}"}}
    if kind == "uuid":
        return {"$uuid": str(value)}
    return value


def canonical_datetime(value: datetime) -> str:
    """UTC, millisecond precision, `Z` suffix: the form hashing uses for datetimes."""
    dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    dt = dt.replace(microsecond=(dt.microsecond // 1000) * 1000)
    return dt.isoformat().replace("+00:00", "Z")


def value_kind(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "str"
    if isinstance(value, datetime):
        return "datetime"
    if isinstance(value, Decimal):
        return "decimal"
    if isinstance(value, (bytes, bytearray)):  # includes bson.Binary
        return "bytes"
    if isinstance(value, uuid.UUID):
        return "uuid"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    cls = value.__class__
    if cls.__module__.startswith("bson."):
        if cls.__name__ == "Decimal128":
            return "decimal"
        if cls.__name__ == "ObjectId":
            return "objectid"
    return cls.__name__


def type_losses(before: Any, after: Any, path: str = "") -> list[dict[str, str]]:
    """Paths where `before` holds a datetime/decimal/ObjectId and `after` replaces it with a
    different kind at the same path (typically a string from a JSON round-trip). Hashing
    renders these the same, so without this check the change is invisible in diffs."""
    if isinstance(before, dict) and isinstance(after, dict):
        out: list[dict[str, str]] = []
        for key in before:
            if key in after:
                out.extend(type_losses(before[key], after[key], f"{path}.{key}" if path else str(key)))
        return out
    if isinstance(before, list) and isinstance(after, list):
        out = []
        for index, (b, a) in enumerate(zip(before, after)):
            out.extend(type_losses(b, a, f"{path}[{index}]"))
        return out
    before_kind = value_kind(before)
    after_kind = value_kind(after)
    # clearing to null is an explicit, visible change (the hash differs), not a lost type
    if before_kind in _RICH_KINDS and after_kind not in {before_kind, "null"}:
        return [{"path": path or "$", "before_type": before_kind, "after_type": after_kind}]
    return []


class _NotWrapper:
    pass


_NOT_WRAPPER = _NotWrapper()


def _decode_wrapper(value: dict[str, Any], hooks: Hooks) -> Any:
    if len(value) != 1:
        return _NOT_WRAPPER
    (key, raw), = value.items()
    if key == "$date":
        return _decode_date(raw)
    if key in {"$numberLong", "$numberInt"} and isinstance(raw, str):
        return int(raw)
    if key == "$numberDouble" and isinstance(raw, str):
        return float(raw)
    if key in {"$numberDecimal", "$oid"} and isinstance(raw, str) and key in hooks:
        return hooks[key](raw)
    # binary/uuid need a store that holds them (Mongo hooks); elsewhere the wrapper stays as-is
    if key == "$uuid" and isinstance(raw, str) and "$uuid" in hooks:
        return hooks["$uuid"](raw)
    if key == "$binary" and isinstance(raw, dict) and isinstance(raw.get("base64"), str) and "$binary" in hooks:
        return hooks["$binary"](raw)
    return _NOT_WRAPPER


def _decode_date(raw: Any) -> Any:
    if isinstance(raw, dict) and set(raw) == {"$numberLong"}:
        raw = int(raw["$numberLong"])
    if isinstance(raw, bool):
        raise ValueError(f"invalid $date value: {raw!r}")
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(raw / 1000, tz=timezone.utc)
    if isinstance(raw, str):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"invalid $date value: {raw!r}") from exc
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    raise ValueError(f"invalid $date value: {raw!r}")
