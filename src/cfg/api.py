# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Stable read API over cfgit history, for tools that should not read `cfgit_history` /
`cfgit_heads` directly (their storage shape can change between versions).

    import cfg
    h = cfg.history("feature_flags:new_router", config_file="~/.config/cfgit/x.cfg.toml", env="prod")
    for e in h["entries"]:
        print(e["seq"], e["author"], e["recorded_at"], [c["path"] for c in e["changes"]])

Both functions return plain JSON-able dicts tagged with `schema_version`. The shape is
documented in docs/HISTORY_CONTRACT.md; fields are only added within a schema_version.
Pass `engine=` to reuse an open engine instead of a config file.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from cfg.core.engine import Engine, RecordRef

SCHEMA_VERSION = 1

_ENTRY_FIELDS = ("seq", "oid", "parent_oid", "op", "author", "recorded_at", "message", "tags", "changes")


def history(
    record: str,
    *,
    engine: Engine | None = None,
    config_file: str | Path | None = None,
    env: str = "dev",
    limit: int | None = None,
    since: datetime | str | None = None,
) -> dict[str, Any]:
    """Versions of one record, newest first, each with the fields that changed."""
    from cfg.interfaces.actions import _parse_since, parse_record, to_json

    eng = engine or _engine(config_file, env)
    ref: RecordRef = parse_record(record)
    since_dt = _parse_since(since) if isinstance(since, str) else since
    rows = eng.log(ref, limit=limit, since=since_dt)
    entries = [{key: row.get(key) for key in _ENTRY_FIELDS} for row in rows]
    for entry, row in zip(entries, rows):
        entry["tags"] = list(entry["tags"] or [])
        entry["identity"] = (row.get("meta") or {}).get("identity")
    return to_json({"schema_version": SCHEMA_VERSION, "env": eng.env, "record": record, "entries": entries})


def heads(
    collection: str | None = None,
    *,
    engine: Engine | None = None,
    config_file: str | Path | None = None,
    env: str = "dev",
) -> dict[str, Any]:
    """Current state of every record (or one collection's): state, head seq/oid and when the
    current version took effect (`last_changed_at`)."""
    from cfg.interfaces.actions import to_json

    eng = engine or _engine(config_file, env)
    rows = [row for row in eng.status() if collection is None or row.collection == collection]
    records = [
        {
            "collection": row.collection,
            "record_id": row.record_id,
            "state": row.state,
            "seq": row.head_seq,
            "oid": row.head_oid,
            "last_changed_at": row.last_changed_at,
        }
        for row in rows
    ]
    return to_json({"schema_version": SCHEMA_VERSION, "env": eng.env, "records": records})


def _engine(config_file: str | Path | None, env: str) -> Engine:
    from cfg.interfaces.actions import ActionContext, make_engine

    path = str(Path(config_file).expanduser()) if config_file else None
    return make_engine(ActionContext(config_file=path, env=env))
