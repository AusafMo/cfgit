# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Issue #45: create (`cfg add`) and versioned delete (`cfg rm`)."""
from __future__ import annotations

import pytest

from cfg.adapters.base import NoSuchConfig
from cfg.core.config import CollectionConfig, IdentityConfig, PermissionConfig, SecretsConfig
from cfg.core.engine import RecordRef, SecretBlocked
from cfg.core.authz import PermissionDenied
from cfg.interfaces import actions

from test_engine_safety import _engine

REF = RecordRef("demo", "flag")


def test_add_inserts_and_records_seq_1() -> None:
    engine, adapter = _engine()
    result = engine.add(REF, {"mode": "on"}, message="new flag")
    assert result["state"] == "added" and result["seq"] == 1
    assert adapter.records[("demo", "flag")] == {"mode": "on", "id": "flag"}
    assert adapter.history[-1]["op"] == "add"
    assert engine.status(REF)[0].state == "clean"


def test_add_fills_live_when_so_the_new_record_is_clean() -> None:
    coll = CollectionConfig(name="demo", id_field="id", live_when={"active": True})
    engine, adapter = _engine(collection=coll)
    engine.add(REF, {"mode": "on"}, message="new")
    assert adapter.records[("demo", "flag")]["active"] is True
    assert engine.status(REF)[0].state == "clean"
    with pytest.raises(ValueError, match="would not be live"):
        engine.add(RecordRef("demo", "other"), {"active": False}, message="x")


def test_add_refuses_existing_and_mismatched_id() -> None:
    engine, _ = _engine(records={("demo", "flag"): {"id": "flag"}})
    with pytest.raises(ValueError, match="already exists"):
        engine.add(REF, {"mode": "on"}, message="dup")
    with pytest.raises(ValueError, match="does not match"):
        engine.add(RecordRef("demo", "x"), {"id": "y"}, message="bad")


def test_add_runs_secret_scan_and_dry_run_writes_nothing() -> None:
    engine, adapter = _engine(secrets=SecretsConfig(block_fields=("*api_key*",), block_values=()))
    with pytest.raises(SecretBlocked):
        engine.add(REF, {"api_key": "x"}, message="leak")
    preview = engine.add(REF, {"mode": "on"}, message="m", dry_run=True)
    assert preview["state"] == "would_add"
    assert adapter.records == {} and adapter.history == []


def test_add_refuses_history_without_live_unless_tombstoned() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag"}})
    engine.import_records(REF, message="seed")
    del adapter.records[("demo", "flag")]  # deleted outside cfgit
    with pytest.raises(ValueError, match="cfg restore"):
        engine.add(REF, {"mode": "on"}, message="again")


def test_rm_deletes_and_leaves_a_tombstone_with_the_last_doc() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "mode": "on"}})
    engine.import_records(REF, message="seed")
    result = engine.rm(REF, message="stale flag")
    assert result["state"] == "deleted" and result["seq"] == 2
    assert ("demo", "flag") not in adapter.records
    tomb = adapter.history[-1]
    assert tomb["op"] == "delete"
    assert tomb["doc"] == {"id": "flag", "mode": "on"}
    assert tomb["oid"] != tomb["parent_oid"]
    assert engine.status(REF)[0].state == "deleted"
    assert [row["op"] for row in engine.log(REF)][:2] == ["delete", "import"]


def test_rm_refuses_drift_and_missing() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "mode": "on"}})
    engine.import_records(REF, message="seed")
    adapter.records[("demo", "flag")]["mode"] = "off"
    assert engine.rm(REF, message="x")["state"] == "changed_outside_cfgit"
    assert ("demo", "flag") in adapter.records
    with pytest.raises(NoSuchConfig):
        engine.rm(RecordRef("demo", "nope"), message="x")


def test_rm_of_untracked_record_still_keeps_the_doc() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "mode": "on"}})
    engine.rm(REF, message="cleanup")
    assert adapter.history[-1]["seq"] == 1
    assert adapter.history[-1]["doc"]["mode"] == "on"


def test_restore_reinserts_a_deleted_record() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "mode": "on"}})
    engine.import_records(REF, message="seed")
    engine.rm(REF, message="gone")
    result = engine.restore(REF, "@1", message="bring it back")
    assert result["state"] == "restored_deleted"
    assert adapter.records[("demo", "flag")] == {"id": "flag", "mode": "on"}
    assert engine.status(REF)[0].state == "clean"


def test_add_after_rm_continues_history() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "mode": "on"}})
    engine.import_records(REF, message="seed")
    engine.rm(REF, message="gone")
    result = engine.add(REF, {"mode": "off"}, message="recreate")
    assert result["seq"] == 3
    assert adapter.history[-1]["parent_oid"] == adapter.history[-2]["oid"]


def test_system_restore_never_resurrects_or_deletes_on_tombstones() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "mode": "on"}})
    engine.import_records(REF, message="seed")
    engine.tag("before-rm")
    engine.rm(REF, message="gone")
    engine.tag("after-rm")
    report = engine.restore_system_tag("after-rm", message="x")
    assert ("demo", "flag") not in adapter.records
    assert report["results"][0]["state"] == "unchanged"
    engine.restore_system_tag("before-rm", message="back")
    assert ("demo", "flag") in adapter.records
    report = engine.restore_system_tag("after-rm", message="x", dry_run=True)
    assert report["results"][0]["state"] == "deleted_at_target"


def test_rm_permission_can_be_admin_only() -> None:
    engine, _ = _engine(
        records={("demo", "flag"): {"id": "flag"}},
        identity_config=IdentityConfig(),
    )
    env = engine.config.envs["dev"]
    object.__setattr__(env, "permissions", PermissionConfig(admin_actions=("rm",)))
    with pytest.raises(PermissionDenied, match="admin"):
        engine.rm(REF, message="x")


def test_actions_rm_blocks_on_references_unless_forced(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    fake = types.ModuleType("cfg_impact.overview")
    fake.references = lambda engine, record: [{"collection": "demo", "record_id": "router"}]
    fake.code_references = lambda engine, record: {"checked": False, "matches": []}
    monkeypatch.setitem(sys.modules, "cfg_impact.overview", fake)
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag"}})
    result, code = actions.rm(engine, "demo:flag", message="x")
    assert result["state"] == "blocked_by_references" and code == actions.EXIT_DIRTY
    assert ("demo", "flag") in adapter.records
    preview, _ = actions.rm(engine, "demo:flag", message="x", dry_run=True)
    assert preview["state"] == "would_delete" and preview["blocked_by_references"] is True
    result, code = actions.rm(engine, "demo:flag", message="x", force=True)
    assert result["state"] == "deleted" and result["forced"] is True


def test_named_actions_add_and_rm() -> None:
    engine, adapter = _engine()
    actions.run_named_action("add", engine, {"record": "demo:flag", "doc": '{"mode": "on"}', "message": "m"})
    assert adapter.records[("demo", "flag")]["mode"] == "on"
    result, _ = actions.run_named_action("rm", engine, {"record": "demo:flag", "message": "m", "force": True})
    assert result["state"] == "deleted"
