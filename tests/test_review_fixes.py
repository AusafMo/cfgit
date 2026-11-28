# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Regressions found in the pre-0.5 review of the #45-#51 changes. One test per finding."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import uuid

import pytest

from cfg.core.codec import decode_extended_json, encode_extended_json, type_losses
from cfg.core.config import CollectionConfig, PermissionConfig, SecretsConfig
from cfg.core.engine import Engine, RecordRef, SecretBlocked, promoted_doc
from cfg.core.authz import PermissionDenied
from cfg.core.validation import ValidationFailed
from cfg.interfaces import actions

from test_engine_safety import _engine
from test_promote import _envs

REF = RecordRef("demo", "flag")


def _with_path(engine: Engine, tmp_path: Path) -> Engine:
    engine.config = replace(engine.config, path=tmp_path / ".cfg.toml")
    return engine


# 1. promote never carries the source's storage id
def test_promote_keeps_target_id_and_drops_source_id() -> None:
    coll = CollectionConfig(name="flags", id_field="id")  # _id hashed (not ignored)
    assert promoted_doc({"_id": "dev", "id": "r", "m": 1}, {"_id": "prod", "id": "r", "m": 0}, coll)["_id"] == "prod"
    assert "_id" not in promoted_doc({"_id": "dev", "id": "r"}, None, coll)
    dev, prod, _, prod_a = _envs({("flags", "r"): {"_id": "dev", "id": "r", "m": 1}},
                                 {("flags", "r"): {"_id": "prod", "id": "r", "m": 0}}, coll=coll)
    prod.import_records(RecordRef("flags", "r"), message="seed")
    result, _ = actions.promote(prod, "flags:r", from_env="dev", message="ship", source=dev)
    assert result["state"] == "committed"
    assert prod.status(RecordRef("flags", "r"))[0].state == "clean"


# 2. a tombstone is never restored as content, and diffs as an empty doc
def test_single_restore_refuses_a_tombstone_target() -> None:
    engine, adapter = _engine()
    engine.add(REF, {"v": 1}, message="v1")
    engine.rm(REF, message="rm")
    engine.add(REF, {"v": 2}, message="v2")
    with pytest.raises(ValueError, match="tombstone"):
        engine.restore(REF, "@2", message="to tombstone")
    assert adapter.records[("demo", "flag")]["v"] == 2
    assert {c["op"] for c in engine.diff(REF, "@1", "@2")} == {"remove"}


# 3. --no-validate works even when the validator cannot load; doctor reports instead of crashing
def test_no_validate_survives_a_broken_validator(tmp_path: Path) -> None:
    coll = CollectionConfig(name="demo", id_field="id", validate_schema="missing.json")
    engine, adapter = _engine(collection=coll, records={("demo", "flag"): {"id": "flag", "v": 1}})
    _with_path(engine, tmp_path)
    engine.import_records(REF, message="seed")
    with pytest.raises(ValidationFailed, match="could not be loaded"):
        engine.commit(REF, {"id": "flag", "v": 2}, message="x")
    engine.skip_validation = True
    assert engine.commit(REF, {"id": "flag", "v": 2}, message="hotfix")["state"] == "committed"
    assert "could not be loaded" in adapter.history[-1]["meta"]["validation_problems"][0]
    engine.skip_validation = False
    report = engine.doctor()
    assert report["validation_failures"] and report["ok"] is False


# 4. name-based secret rules still apply to bytes/binary values
def test_secret_name_rule_covers_bytes() -> None:
    engine, _ = _engine(
        records={("demo", "flag"): {"id": "flag", "signing_private_key": b"\x00secret"}},
        secrets=SecretsConfig(block_fields=("*private_key*",), block_values=()),
    )
    with pytest.raises(SecretBlocked):
        engine.import_records(REF, message="import")


# 5. list ops decode Extended JSON and compare type-strictly
def test_list_ops_decode_values_and_do_not_conflate_bool_and_int() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "flags": [1, True, 1.5],
                                                          "at": [datetime(2026, 1, 1, tzinfo=timezone.utc)]}})
    engine.import_records(REF, message="seed")
    actions.set_fields(engine, "demo:flag", actions.parse_assignments(["flags-=1"]), message="m")
    assert adapter.records[("demo", "flag")]["flags"] == [True, 1.5]
    actions.set_fields(engine, "demo:flag", actions.parse_assignments(['at-={"$date": "2026-01-01T00:00:00Z"}']), message="m")
    assert adapter.records[("demo", "flag")]["at"] == []


# 6. commit-path validation sees the secret values the adapter will keep
def test_commit_validation_includes_live_secret_values(tmp_path: Path) -> None:
    (tmp_path / "s.json").write_text(json.dumps({"type": "object", "required": ["api_key"]}))
    coll = CollectionConfig(name="demo", id_field="id", secret_fields=("api_key",), validate_schema="s.json")
    engine, _ = _engine(collection=coll, records={("demo", "flag"): {"id": "flag", "api_key": "k", "v": 1}})
    _with_path(engine, tmp_path)
    engine.import_records(REF, message="seed")
    head_doc = engine.resolve_ref(REF, "HEAD")["doc"]  # secrets stripped
    assert "api_key" not in head_doc
    assert engine.commit(REF, {**head_doc, "v": 2}, message="edit from HEAD")["state"] == "committed"
    assert engine.commit_preview(REF, {**head_doc, "v": 3})["state"] == "would_commit"


# 7. contract timestamps are timezone-aware even when the store returns naive datetimes
def test_contract_timestamps_are_utc_aware() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag"}})
    engine.import_records(REF, message="seed")
    for row in adapter.history:
        row["recorded_at"] = row["recorded_at"].replace(tzinfo=None)
        row["valid_from"] = row["valid_from"].replace(tzinfo=None)
    entry = engine.log(REF)[0]
    assert entry["recorded_at"].tzinfo is not None
    assert engine.status(REF)[0].last_changed_at.tzinfo is not None
    assert actions.to_json(entry)["recorded_at"].endswith("+00:00")


# 8. dry runs need no message (MCP/UI default message is "")
def test_dry_runs_without_message() -> None:
    engine, _ = _engine(records={("demo", "flag"): {"id": "flag"}})
    assert engine.rm(REF, message="", dry_run=True)["state"] == "would_delete"
    assert engine.add(RecordRef("demo", "n"), {"v": 1}, message="", dry_run=True)["state"] == "would_add"
    with pytest.raises(ValueError):
        engine.rm(REF, message="")


# 9. clearing a datetime to null is allowed
def test_clearing_a_datetime_is_not_a_type_loss() -> None:
    assert type_losses({"at": datetime(2026, 1, 1)}, {"at": None}) == []
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "at": datetime(2026, 1, 1, tzinfo=timezone.utc)}})
    engine.import_records(REF, message="seed")
    result, _ = actions.set_fields(engine, "demo:flag", [("at", None)], message="clear")
    assert result["state"] == "committed" and adapter.records[("demo", "flag")]["at"] is None


# 10. cfg edit refuses to overwrite a write made while the editor was open
def test_edit_refuses_concurrent_write(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from cfg.cli import main as cli

    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "orgs": ["a"]}})
    engine.import_records(REF, message="seed")

    def editor(doc):
        # a teammate appends while the editor is open
        actions.set_fields(engine, "demo:flag", actions.parse_assignments(["orgs+=teammate"]), message="t")
        return {**json.loads(json.dumps(actions.to_json(doc))), "note": "mine"}

    monkeypatch.setattr(cli, "_edit_in_editor", editor)
    monkeypatch.setattr(cli, "_engine", lambda *a, **k: engine)
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: engine.config)
    code = cli.main(["edit", "demo:flag", "-m", "edit", "--json"])
    assert code == actions.EXIT_DIRTY
    saved = Path(capsys.readouterr().out.split('"your_edit_saved_to": "')[1].split('"')[0])
    assert json.loads(saved.read_text())["note"] == "mine"
    saved.unlink()
    assert adapter.records[("demo", "flag")]["orgs"] == ["a", "teammate"]


# 11. bytes / UUID survive the export round-trip, and losing them is a guarded type change
def test_bytes_and_uuid_round_trip_and_are_guarded() -> None:
    blob, uid = b"\x00\x01\x02", uuid.uuid4()
    wire = json.loads(json.dumps(encode_extended_json({"blob": blob, "id": uid})))
    assert wire["blob"] == {"$binary": {"base64": "AAEC", "subType": "00"}}
    hooks = {"$binary": lambda raw: __import__("base64").b64decode(raw["base64"]), "$uuid": uuid.UUID}
    assert decode_extended_json(wire, hooks) == {"blob": blob, "id": uid}
    assert decode_extended_json(wire) == wire  # no hook (Postgres): left as-is, never a crash
    assert type_losses({"blob": blob}, {"blob": str(blob)}) == [{"path": "blob", "before_type": "bytes", "after_type": "str"}]


# suspected items from the review
def test_promote_can_be_admin_only_and_reports_promote_op() -> None:
    dev, prod, _, prod_a = _envs({("flags", "router"): {"id": "router", "m": 1}}, {("flags", "router"): {"id": "router", "m": 0}})
    prod.import_records(RecordRef("flags", "router"), message="seed")
    sent: list[dict] = []
    from cfg.core.config import NotifyConfig

    prod.config = replace(prod.config, envs={**prod.config.envs, "prod": replace(prod.config.envs["prod"], notify=NotifyConfig(webhook="x"))})
    prod.notifier = sent.append
    actions.promote(prod, "flags:router", from_env="dev", message="ship", source=dev)
    assert sent[0]["op"] == "promote"
    prod.config = replace(prod.config, envs={**prod.config.envs, "prod": replace(
        prod.config.envs["prod"], permissions=PermissionConfig(admin_actions=("promote",)))})
    with pytest.raises(PermissionDenied):
        actions.promote(prod, "flags:router", from_env="dev", message="ship", source=dev)


def test_promote_refuses_if_target_moved_after_it_was_read(monkeypatch: pytest.MonkeyPatch) -> None:
    dev, prod, _, prod_a = _envs({("flags", "router"): {"id": "router", "m": 1, "endpoint": "dev"}},
                                 {("flags", "router"): {"id": "router", "m": 0, "endpoint": "prod"}})
    prod.import_records(RecordRef("flags", "router"), message="seed")
    real_commit = prod.commit

    def commit_after_concurrent_write(*args, **kwargs):
        real_commit(RecordRef("flags", "router"), {"id": "router", "m": 0, "endpoint": "prod-new"}, message="concurrent")
        return real_commit(*args, **kwargs)

    monkeypatch.setattr(prod, "commit", commit_after_concurrent_write)
    result, code = actions.promote(prod, "flags:router", from_env="dev", message="ship", source=dev)
    assert result["state"] == "stale_base" and code == actions.EXIT_DIRTY
    assert prod_a.records[("flags", "router")]["endpoint"] == "prod-new"


def test_rm_reference_scan_matches_whole_ids_only() -> None:
    import importlib
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "plugins" / "cfg_impact"))
    overview = importlib.import_module("cfg_impact.overview")
    engine, _ = _engine(records={
        ("demo", "router"): {"id": "router"},
        ("demo", "a"): {"id": "a", "uses": "new_router"},
        ("demo", "b"): {"id": "b", "uses": "router_v2"},
        ("demo", "c"): {"id": "c", "uses": ["router"]},
        ("demo", "ab"): {"id": "ab"},
        ("demo", "d"): {"id": "d", "uses": "ab"},
    })
    engine.import_records(None, message="seed")
    assert [r["record_id"] for r in overview.references(engine, "demo:router")] == ["c"]
    assert [r["record_id"] for r in overview.references(engine, "demo:ab")] == ["d"]  # short ids too


def test_set_does_not_rewrite_literal_wrappers_already_in_live() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "legacy": {"$date": "2026-01-01T00:00:00Z"}, "v": 1}})
    engine.import_records(REF, message="seed")
    actions.set_fields(engine, "demo:flag", [("v", 2)], message="unrelated")
    assert adapter.records[("demo", "flag")]["legacy"] == {"$date": "2026-01-01T00:00:00Z"}


# --- second review pass ---------------------------------------------------------------------


def test_list_ops_match_naive_store_datetimes_and_nested_values_strictly() -> None:
    naive = datetime(2026, 1, 1)  # Mongo returns naive UTC datetimes
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "dates": [naive], "nested": [{"a": 1}, {"a": True}]}})
    engine.import_records(REF, message="seed")
    actions.set_fields(engine, "demo:flag", actions.parse_assignments(['dates+={"$date": "2026-01-01T00:00:00Z"}']), message="m")
    assert adapter.records[("demo", "flag")]["dates"] == [naive]  # already present: no duplicate
    actions.set_fields(engine, "demo:flag", actions.parse_assignments(['dates-={"$date": "2026-01-01T00:00:00Z"}']), message="m")
    assert adapter.records[("demo", "flag")]["dates"] == []
    actions.set_fields(engine, "demo:flag", actions.parse_assignments(['nested-={"a": true}']), message="m")
    assert adapter.records[("demo", "flag")]["nested"] == [{"a": 1}]


def test_promote_keeps_content_id_when_store_has_no_storage_id() -> None:
    coll = CollectionConfig(name="flags", id_field="id")
    src = {"_id": "legacy-2", "id": "r"}
    assert promoted_doc(src, {"_id": "legacy-1", "id": "r"}, coll, storage_id_field=None)["_id"] == "legacy-2"
    assert promoted_doc(src, None, coll, storage_id_field=None)["_id"] == "legacy-2"


def test_impact_on_a_tombstone_is_consistent() -> None:
    import importlib
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "plugins" / "cfg_impact"))
    overview = importlib.import_module("cfg_impact.overview")
    engine, _ = _engine(records={("demo", "flag"): {"id": "flag", "v": 1}})
    engine.import_records(REF, message="seed")
    engine.rm(REF, message="rm")
    report = overview.deterministic_overview(engine, "demo:flag", a="@1", b="@2")
    assert report["change_count"] == 2
    assert not any("No effective diff" in u for u in report["unknowns"])


def test_rm_reference_scan_handles_non_ascii_ids() -> None:
    import importlib
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "plugins" / "cfg_impact"))
    overview = importlib.import_module("cfg_impact.overview")
    engine, _ = _engine(records={("demo", "café"): {"id": "café"}, ("demo", "x"): {"id": "x", "uses": "café"}})
    engine.import_records(None, message="seed")
    assert [r["record_id"] for r in overview.references(engine, "demo:café")] == ["x"]


def test_explicit_null_secret_keeps_live_value_like_the_adapters(tmp_path: Path) -> None:
    (tmp_path / "s.json").write_text(json.dumps({"type": "object", "properties": {"api_key": {"type": "string"}},
                                                 "required": ["api_key"]}))
    coll = CollectionConfig(name="demo", id_field="id", secret_fields=("api_key",), validate_schema="s.json")
    engine, adapter = _engine(collection=coll, records={("demo", "flag"): {"id": "flag", "api_key": "k", "v": 1}})
    _with_path(engine, tmp_path)
    engine.import_records(REF, message="seed")
    assert engine.commit(REF, {"id": "flag", "api_key": None, "v": 2}, message="m")["state"] == "committed"
    assert adapter.records[("demo", "flag")]["api_key"] == "k"


def test_full_doc_commit_with_expected_live_oid_refuses_stale_base() -> None:
    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "v": 1}})
    engine.import_records(REF, message="seed")
    read = engine.resolve_ref(REF, "=live")["oid"]
    engine.commit(REF, {"id": "flag", "v": 2}, message="someone else")
    result, code = actions.run_named_action("commit", engine, {
        "record": "demo:flag", "doc": {"id": "flag", "v": 9}, "message": "agent", "expected_live_oid": read,
    })
    assert result["state"] == "stale_base" and code == actions.EXIT_DIRTY
    assert adapter.records[("demo", "flag")]["v"] == 2
