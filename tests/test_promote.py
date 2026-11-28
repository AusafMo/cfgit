# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Issue #47: promote a record (or a tagged set) between envs."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from cfg.core.config import CollectionConfig, EnvConfig, HistoryConfig, ProjectConfig, SecretsConfig
from cfg.core.engine import Engine, RecordRef, TypeChangeBlocked, promoted_doc
from cfg.interfaces import actions

from test_engine_safety import FakeAdapter

REF = RecordRef("flags", "router")
COLL = CollectionConfig(
    name="flags",
    id_field="id",
    ignore_fields=("_id", "updated_at"),
    secret_fields=("provider.api_key",),
    promote_ignore=("endpoint",),
)


def _envs(dev_records=None, prod_records=None, coll=COLL):
    project = ProjectConfig(
        name="t",
        path=Path("/tmp/.cfg.toml"),
        history=HistoryConfig(),
        collections=(coll,),
        envs={
            "dev": EnvConfig(name="dev", database="fake", uri="", db="d"),
            "prod": EnvConfig(name="prod", database="fake", uri="", db="p"),
        },
        secrets=SecretsConfig(),
    )
    dev_a = FakeAdapter(project=project, records=dev_records)
    prod_a = FakeAdapter(project=project, records=prod_records)
    prod_a.env_name = "prod"
    dev = Engine(project, dev_a, env="dev", author="dev@example.com")
    prod = Engine(project, prod_a, env="prod", author="ops@example.com")
    return dev, prod, dev_a, prod_a


DEV_DOC = {"_id": "dev-oid", "id": "router", "mode": "percent", "percent": 50,
           "endpoint": "https://dev.internal", "updated_at": "dev-time", "provider": {"api_key": "dev-key", "model": "m2"}}
PROD_DOC = {"_id": "prod-oid", "id": "router", "mode": "off", "endpoint": "https://prod.internal",
            "updated_at": "prod-time", "provider": {"api_key": "prod-key", "model": "m1"}}


def test_promoted_doc_keeps_target_env_local_values() -> None:
    out = promoted_doc(DEV_DOC, PROD_DOC, COLL)
    assert out["mode"] == "percent" and out["percent"] == 50
    assert out["provider"] == {"model": "m2", "api_key": "prod-key"}
    assert out["endpoint"] == "https://prod.internal"
    assert out["_id"] == "prod-oid" and out["updated_at"] == "prod-time"


def test_promoted_doc_for_a_new_record_drops_env_local_values() -> None:
    out = promoted_doc(DEV_DOC, None, COLL)
    assert "endpoint" not in out and "_id" not in out and "updated_at" not in out
    assert out["provider"] == {"model": "m2"}


def test_promote_updates_target_with_provenance() -> None:
    dev, prod, _, prod_a = _envs({("flags", "router"): DEV_DOC}, {("flags", "router"): PROD_DOC})
    dev.import_records(REF, message="seed")
    prod.import_records(REF, message="seed")
    result, code = actions.promote(prod, "flags:router", from_env="dev", message="ship 50%", source=dev)
    assert code == actions.EXIT_OK and result["state"] == "committed"
    live = prod_a.records[("flags", "router")]
    assert live["percent"] == 50 and live["endpoint"] == "https://prod.internal"
    assert live["provider"]["api_key"] == "prod-key"
    meta = prod_a.history[-1]["meta"]
    assert meta["promoted_from"] == {"env": "dev", "ref": "=live", "seq": None, "oid": result["from"]["oid"]}
    assert prod_a.history[-1]["author"] == "ops@example.com"


def test_promote_dry_run_shows_target_diff_and_writes_nothing() -> None:
    dev, prod, _, prod_a = _envs({("flags", "router"): DEV_DOC}, {("flags", "router"): PROD_DOC})
    prod.import_records(REF, message="seed")
    before = len(prod_a.history)
    result, _ = actions.promote(prod, "flags:router", from_env="dev", message="x", dry_run=True, source=dev)
    assert result["state"] == "would_commit"
    paths = {c["path"] for c in result["changes"]}
    assert paths == {"mode", "percent", "provider.model"}
    assert len(prod_a.history) == before


def test_promote_creates_missing_record_in_target() -> None:
    dev, prod, _, prod_a = _envs({("flags", "router"): DEV_DOC}, {})
    result, _ = actions.promote(prod, "flags:router", from_env="dev", message="new", source=dev)
    assert result["state"] == "added"
    assert prod_a.history[-1]["op"] == "add"
    assert prod_a.history[-1]["meta"]["promoted_from"]["env"] == "dev"
    assert "endpoint" not in prod_a.records[("flags", "router")]


def test_promote_specific_source_version_and_guards() -> None:
    dev, prod, dev_a, prod_a = _envs({("flags", "router"): DEV_DOC}, {("flags", "router"): PROD_DOC})
    dev.import_records(REF, message="seed")
    dev.commit(REF, {**DEV_DOC, "percent": 90}, message="bump")
    prod.import_records(REF, message="seed")
    actions.promote(prod, "flags:router", from_env="dev", ref="@1", message="ship v1", source=dev)
    assert prod_a.records[("flags", "router")]["percent"] == 50
    assert prod_a.history[-1]["meta"]["promoted_from"]["seq"] == 1
    # target drift refuses
    prod_a.records[("flags", "router")]["mode"] = "hand-edited"
    result, code = actions.promote(prod, "flags:router", from_env="dev", message="x", source=dev)
    assert result["state"] == "changed_outside_cfgit" and code == actions.EXIT_DIRTY
    with pytest.raises(ValueError, match="different"):
        actions.promote(prod, "flags:router", from_env="prod", message="x", source=dev)


def test_promote_respects_target_type_guard() -> None:
    when = datetime(2026, 1, 1, tzinfo=timezone.utc)
    dev, prod, _, _ = _envs(
        {("flags", "router"): {"id": "router", "at": "2026-01-01T00:00:00Z", "mode": "on"}},
        {("flags", "router"): {"id": "router", "at": when}},
    )
    prod.import_records(REF, message="seed")
    with pytest.raises(TypeChangeBlocked):
        actions.promote(prod, "flags:router", from_env="dev", message="x", source=dev)


def test_promote_tag_preflights_then_applies() -> None:
    dev, prod, dev_a, prod_a = _envs(
        {("flags", "router"): DEV_DOC, ("flags", "beta"): {"id": "beta", "mode": "on"}},
        {("flags", "router"): PROD_DOC, ("flags", "beta"): {"id": "beta", "mode": "off"}},
    )
    dev.import_records(None, message="seed")
    dev.tag("release-x")
    prod.import_records(None, message="seed")
    prod_a.records[("flags", "beta")]["mode"] = "drifted"
    blocked, code = actions.promote(prod, None, from_env="dev", tag="release-x", message="r", source=dev)
    assert blocked["state"] == "blocked" and code == actions.EXIT_DIRTY
    assert prod_a.records[("flags", "router")]["mode"] == "off"  # nothing written
    prod.adopt(RecordRef("flags", "beta"), message="adopt")
    done, _ = actions.promote(prod, None, from_env="dev", tag="release-x", message="r", source=dev)
    assert done["state"] == "promoted"
    assert prod_a.records[("flags", "beta")]["mode"] == "on"
    assert prod_a.records[("flags", "router")]["mode"] == "percent"
