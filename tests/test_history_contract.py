# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Issue #48: stable history read contract (log with field diffs, since, last_changed_at,
cfg.history / cfg.heads)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import cfg
from cfg.core.config import CollectionConfig
from cfg.core.engine import RecordRef
from cfg.interfaces import actions

from test_engine_safety import _engine

REF = RecordRef("demo", "flag")


def _history_engine():
    coll = CollectionConfig(name="demo", id_field="id", ignore_fields=("updated_at",))
    engine, adapter = _engine(collection=coll, records={("demo", "flag"): {"id": "flag", "mode": "on", "orgs": ["a"]}})
    engine.import_records(REF, message="seed")
    engine.commit(REF, {"id": "flag", "mode": "off", "orgs": ["a"], "updated_at": "x"}, message="turn off")
    actions.set_fields(engine, "demo:flag", actions.parse_assignments(["orgs+=b"]), message="add b")
    return engine, adapter


def test_log_entries_carry_field_level_changes() -> None:
    engine, _ = _history_engine()
    entries = engine.log(REF)
    assert [e["seq"] for e in entries] == [3, 2, 1]
    assert "doc" not in entries[0]
    assert entries[0]["changes"] == [{"path": "orgs", "op": "change", "before": ["a"], "after": ["a", "b"]}]
    assert entries[1]["changes"] == [{"path": "mode", "op": "change", "before": "on", "after": "off"}]  # updated_at ignored
    assert {c["path"] for c in entries[2]["changes"]} == {"id", "mode", "orgs"}
    assert all(c["op"] == "add" for c in entries[2]["changes"])


def test_limit_still_diffs_the_oldest_returned_entry_against_its_parent() -> None:
    engine, _ = _history_engine()
    [entry] = engine.log(REF, limit=1)
    assert entry["seq"] == 3
    assert entry["changes"][0]["path"] == "orgs"


def test_since_filters_by_recorded_at() -> None:
    engine, adapter = _history_engine()
    base = datetime(2026, 11, 1, tzinfo=timezone.utc)
    for i, row in enumerate(adapter.history):
        row["recorded_at"] = base + timedelta(days=i)
    entries = engine.log(REF, since=base + timedelta(days=1))
    assert [e["seq"] for e in entries] == [3, 2]
    assert entries[-1]["changes"][0]["path"] == "mode"  # still diffed against seq 1


def test_tombstone_and_readd_diffs() -> None:
    engine, _ = _history_engine()
    engine.rm(REF, message="gone")
    engine.add(REF, {"mode": "on"}, message="back")
    entries = engine.log(REF, limit=2)
    assert entries[0]["op"] == "add" and all(c["op"] == "add" for c in entries[0]["changes"])
    assert entries[1]["op"] == "delete" and all(c["op"] == "remove" for c in entries[1]["changes"])


def test_status_reports_last_changed_at() -> None:
    engine, adapter = _history_engine()
    row = engine.status(REF)[0]
    assert row.last_changed_at == adapter.history[-1]["valid_from"]
    assert "last_changed_at" in actions.to_json(row)


def test_python_api_contract_shape() -> None:
    engine, _ = _history_engine()
    h = cfg.history("demo:flag", engine=engine, limit=2)
    assert h["schema_version"] == 1 and h["record"] == "demo:flag" and h["env"] == "dev"
    assert set(h["entries"][0]) == {
        "seq", "oid", "parent_oid", "op", "author", "recorded_at", "message", "tags", "changes", "identity",
    }
    json.dumps(h)  # plain JSON
    heads = cfg.heads("demo", engine=engine)
    assert heads["schema_version"] == 1
    assert heads["records"][0]["record_id"] == "flag" and heads["records"][0]["seq"] == 3
    assert heads["records"][0]["last_changed_at"]


def test_named_log_action_accepts_since() -> None:
    engine, _ = _history_engine()
    rows, _ = actions.run_named_action("log", engine, {"record": "demo:flag", "since": "2000-01-01"})
    assert [r["seq"] for r in rows] == [3, 2, 1]
    assert actions._parse_since("2026-11-01") == datetime(2026, 11, 1, tzinfo=timezone.utc)
    recent = actions._parse_since("7d")
    assert timedelta(days=6) < datetime.now(timezone.utc) - recent < timedelta(days=8)
