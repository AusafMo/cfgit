# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""What an agent driving cfgit over MCP relies on: show round-trips, single-record restore
previews, and write outcomes it can trust."""
from __future__ import annotations

from datetime import datetime, timezone
import json

import pytest

from cfg.core.engine import RecordRef
from cfg.interfaces import actions

from test_engine_safety import _engine

REF = RecordRef("demo", "flag")
WHEN = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _call(engine, name: str, payload: dict) -> dict:
    return json.loads(json.dumps(actions.envelope(actions.run_named_action, name, engine, payload)))


def test_show_returns_extended_json_that_commits_back_without_a_type_change() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "starts_at": WHEN, "v": 1}})
    engine.import_records(None, message="seed")
    shown = _call(engine, "show", {"record": "demo:flag", "ref": "=live"})
    assert shown["data"]["doc"]["starts_at"] == {"$date": "2026-01-01T00:00:00Z"}
    doc = shown["data"]["doc"]
    doc["v"] = 2
    result = _call(engine, "commit", {"record": "demo:flag", "doc": doc, "message": "edit",
                                      "expected_live_oid": shown["data"]["oid"]})
    assert result["data"]["state"] == "committed", result
    assert adapter.records[("demo", "flag")]["starts_at"] == WHEN


def _versions(engine, adapter) -> None:
    engine.import_records(None, message="seed")
    adapter.records[("demo", "flag")]["v"] = 2
    engine.adopt(REF, message="v2")


def test_single_record_restore_dry_run_previews_changes_and_writes_nothing() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "v": 1}})
    _versions(engine, adapter)
    result = _call(engine, "restore", {"record": "demo:flag", "ref": "@1", "dry_run": True, "message": "m"})
    assert result["status"] == "ok"
    assert result["data"]["state"] == "dry_run"
    assert result["data"]["results"][0]["state"] == "would_restore"
    assert result["data"]["changes"] == [{"path": "v", "op": "change", "before": 2, "after": 1}]
    assert adapter.records[("demo", "flag")]["v"] == 2
    assert engine.adapter.get_head("demo", "flag")["seq"] == 2


def test_restore_dry_run_on_drift_answers_like_the_real_restore() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "v": 1}})
    _versions(engine, adapter)
    adapter.records[("demo", "flag")]["v"] = 99  # edited outside cfgit
    preview = _call(engine, "restore", {"record": "demo:flag", "ref": "@1", "dry_run": True, "message": "m"})
    real = _call(engine, "restore", {"record": "demo:flag", "ref": "@1", "message": "m"})
    assert preview["state"] == real["state"] == "changed_outside_cfgit"
    assert preview["status"] == real["status"] == "dirty"
    assert "--discard-drift" in " ".join(preview["next"]["commands"])


def test_restoring_the_version_a_clean_record_already_has_writes_nothing() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "v": 1}})
    _versions(engine, adapter)
    assert engine.restore(REF, "=HEAD", message="m")["state"] == "unchanged"
    assert engine.adapter.get_head("demo", "flag")["seq"] == 2


def test_restore_dry_run_refuses_a_tombstone_target_like_a_real_restore() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "v": 1}})
    engine.import_records(None, message="seed")
    engine.rm(REF, message="rm")
    with pytest.raises(ValueError, match="tombstone"):
        engine.restore(REF, "@2", message="m", dry_run=True)
    with pytest.raises(ValueError, match="tombstone"):
        engine.restore(REF, "@2", message="m")


def test_restore_dry_run_of_a_deleted_record_would_seed_it() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "v": 1}})
    engine.import_records(None, message="seed")
    engine.rm(REF, message="rm")
    result = engine.restore(REF, "@1", message="m", dry_run=True)
    assert result["results"][0]["state"] == "would_seed"
    assert {c["path"]: c["op"] for c in result["changes"]} == {"id": "add", "v": "add"}
    assert ("demo", "flag") not in adapter.records


def test_llm_narration_never_picks_a_provider_on_its_own() -> None:
    from dataclasses import replace

    from cfg.core.config import ConnectionsConfig
    from cfg.impact.overview import overview

    engine, _ = _engine(records={("demo", "flag"): {"id": "flag", "v": 1}})
    engine.import_records(None, message="seed")
    engine.config = replace(engine.config, connections=ConnectionsConfig(share_with_ai=("*",)))
    assert engine.config.connections.ai_provider is None
    llm = overview(engine, "demo:flag", use_llm=True)["llm"]
    assert llm["blocked"] is True and "ai_provider" in llm["reason"]


def test_doctor_and_whoami_warn_about_a_primary_only_write_concern() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag"}})
    adapter.write_concern_warning = lambda: "MongoDB acknowledges writes from the primary alone (w:1)"
    report, _ = actions.status_report(engine)
    assert any("w:1" in w for w in report["warnings"])
    assert "w:1" in actions.whoami(engine)[0]["write_concern_warning"]
    adapter.write_concern_warning = lambda: (_ for _ in ()).throw(RuntimeError("no privilege"))
    assert actions.whoami(engine)[0]["write_concern_warning"] is None  # a failing probe stays quiet
