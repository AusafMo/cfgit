# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Issue #46: per-collection write-time validation (JSON Schema or Python)."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path

import pytest

from cfg.core.config import BranchesConfig, CollectionConfig, _load_collection
from cfg.core.engine import RecordRef
from cfg.core.validation import ValidationFailed
from cfg.interfaces import actions

from test_engine_safety import _engine

REF = RecordRef("demo", "flag")
SCHEMA = {
    "type": "object",
    "required": ["mode"],
    "properties": {
        "mode": {"enum": ["on", "off", "percent"]},
        "percent": {"type": "integer", "minimum": 0, "maximum": 100},
        "updated": {"type": "string", "format": "date-time"},
    },
}


def _schema_engine(tmp_path: Path, records=None, **kwargs):
    (tmp_path / "flags.schema.json").write_text(json.dumps(SCHEMA))
    coll = CollectionConfig(name="demo", id_field="id", validate_schema="flags.schema.json")
    engine, adapter = _engine(collection=coll, records=records, **kwargs)
    engine.config = replace(engine.config, path=tmp_path / ".cfg.toml")
    return engine, adapter


def _seeded(tmp_path: Path, **kwargs):
    engine, adapter = _schema_engine(tmp_path, records={("demo", "flag"): {"id": "flag", "mode": "on"}}, **kwargs)
    engine.import_records(REF, message="seed")
    return engine, adapter


def test_config_accepts_one_validator_kind() -> None:
    assert _load_collection({"name": "f", "id_field": "id", "validate": {"python": "m:f"}}).validate_python == "m:f"
    with pytest.raises(ValueError):
        _load_collection({"name": "f", "id_field": "id", "validate": {"schema": "a", "python": "b"}})


def test_commit_refuses_invalid_doc_and_writes_nothing(tmp_path: Path) -> None:
    engine, adapter = _seeded(tmp_path)
    before = len(adapter.history)
    with pytest.raises(ValidationFailed) as exc:
        engine.commit(REF, {"id": "flag", "mode": "onn", "percent": "50"}, message="typo")
    assert any(p.startswith("mode:") for p in exc.value.problems)
    assert any(p.startswith("percent:") for p in exc.value.problems)
    assert len(adapter.history) == before
    assert adapter.records[("demo", "flag")]["mode"] == "on"


def test_schema_sees_datetimes_as_iso_strings(tmp_path: Path) -> None:
    engine, _ = _seeded(tmp_path)
    when = datetime(2026, 11, 28, tzinfo=timezone.utc)
    assert engine.commit(REF, {"id": "flag", "mode": "off", "updated": when}, message="ok")["state"] == "committed"


def test_every_write_path_is_validated(tmp_path: Path) -> None:
    engine, adapter = _seeded(tmp_path)
    bad = {"id": "flag", "mode": "nope"}
    with pytest.raises(ValidationFailed):
        engine.commit_preview(REF, bad)
    with pytest.raises(ValidationFailed):
        actions.set_fields(engine, "demo:flag", [("mode", "nope")], message="x")
    with pytest.raises(ValidationFailed):
        engine.commit_many([(REF, bad)], message="x")
    with pytest.raises(ValidationFailed):
        engine.add(RecordRef("demo", "new"), {"mode": "nope"}, message="x")
    with pytest.raises(ValidationFailed):
        actions.import_from_file(engine, [{"record": "demo:flag", "doc": bad}], message="x")
    assert adapter.records[("demo", "flag")]["mode"] == "on"


def test_restore_of_an_old_invalid_version_is_refused(tmp_path: Path) -> None:
    engine, adapter = _schema_engine(tmp_path, records={("demo", "flag"): {"id": "flag", "mode": "legacy"}})
    engine.import_records(REF, message="seed before the schema existed")
    engine.tag("legacy")
    engine.commit(REF, {"id": "flag", "mode": "on"}, message="fix")
    with pytest.raises(ValidationFailed):
        engine.restore(REF, "@1", message="go back")
    blocked = engine.restore_system_tag("legacy", message="back to legacy")
    assert blocked["state"] == "blocked"
    assert blocked["blocked"][0]["state"] == "validation_failed"
    assert adapter.records[("demo", "flag")]["mode"] == "on"


def test_branch_commit_validates(tmp_path: Path) -> None:
    engine, adapter = _seeded(tmp_path, branches=BranchesConfig(enabled=True))
    engine.branch_create("draft", from_branch="main")
    with pytest.raises(ValidationFailed):
        engine.branch_commit("draft", REF, {"id": "flag", "mode": "bad"}, message="x")


def test_no_validate_writes_and_is_audited(tmp_path: Path) -> None:
    engine, adapter = _seeded(tmp_path)
    result, _ = actions.run_named_action("commit", engine, {
        "record": "demo:flag", "doc": {"id": "flag", "mode": "onn"}, "message": "hotfix", "no_validate": True,
    })
    assert result["state"] == "committed"
    meta = adapter.history[-1]["meta"]
    assert meta["validation_skipped"] is True
    assert meta["validation_skipped_reason"] == "hotfix"
    assert meta["validation_problems"]
    # the flag is per call: the next action validates again
    with pytest.raises(ValidationFailed):
        actions.run_named_action("commit", engine, {"record": "demo:flag", "doc": {"id": "flag", "mode": "x"}, "message": "m"})


def test_bulk_dry_run_lists_invalid_rows(tmp_path: Path) -> None:
    engine, _ = _seeded(tmp_path)
    report, _ = actions.bulk_commit(engine, [{"record": "demo:flag", "doc": {"id": "flag", "mode": "x"}}],
                                    message="m", dry_run=True)
    assert report["summary"]["validation_failed"] == 1
    assert report["results"][0]["state"] == "validation_failed"


def test_doctor_reports_live_docs_that_fail(tmp_path: Path) -> None:
    engine, _ = _schema_engine(tmp_path, records={
        ("demo", "flag"): {"id": "flag", "mode": "on"},
        ("demo", "bad"): {"id": "bad", "mode": "maybe"},
    })
    report = engine.doctor()
    assert report["ok"] is False
    assert [r["record_id"] for r in report["validation_failures"]] == ["bad"]


def test_python_validator_next_to_config(tmp_path: Path) -> None:
    (tmp_path / "flag_rules.py").write_text(
        "def check(doc):\n"
        "    return [] if doc.get('mode') in ('on', 'off') else [f\"mode must be on/off, got {doc.get('mode')!r}\"]\n"
        "def boom(doc):\n"
        "    raise RuntimeError('bug')\n"
    )
    coll = CollectionConfig(name="demo", id_field="id", validate_python="flag_rules:check")
    engine, _ = _engine(collection=coll, records={("demo", "flag"): {"id": "flag", "mode": "on"}})
    engine.config = replace(engine.config, path=tmp_path / ".cfg.toml")
    engine.import_records(REF, message="seed")
    with pytest.raises(ValidationFailed, match="mode must be on/off"):
        engine.commit(REF, {"id": "flag", "mode": "maybe"}, message="x")
    assert engine.commit(REF, {"id": "flag", "mode": "off"}, message="ok")["state"] == "committed"

    crash = CollectionConfig(name="demo", id_field="id", validate_python="flag_rules:boom")
    engine2, _ = _engine(collection=crash, records={("demo", "flag"): {"id": "flag", "mode": "on"}})
    engine2.config = replace(engine2.config, path=tmp_path / ".cfg.toml")
    engine2.import_records(REF, message="seed")
    with pytest.raises(ValidationFailed, match="raised RuntimeError"):
        engine2.commit(REF, {"id": "flag", "mode": "off"}, message="x")


def test_restore_validates_with_live_secret_values_put_back(tmp_path: Path) -> None:
    (tmp_path / "needs_key.py").write_text(
        "def check(doc):\n    return [] if doc.get('api_key') else ['api_key is required']\n"
    )
    coll = CollectionConfig(name="demo", id_field="id", secret_fields=("api_key",), validate_python="needs_key:check")
    engine, adapter = _engine(collection=coll, records={("demo", "flag"): {"id": "flag", "api_key": "k", "v": 1}})
    engine.config = replace(engine.config, path=tmp_path / ".cfg.toml")
    engine.import_records(REF, message="seed")
    engine.commit(REF, {"id": "flag", "api_key": "k", "v": 2}, message="bump")
    # history has api_key stripped; the adapter carries the live value over on write
    assert "api_key" not in adapter.history[0]["doc"]
    assert engine.restore(REF, "@1", message="back")["state"] == "restored"
