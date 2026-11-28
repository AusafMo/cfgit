# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Issue #53: writes never change ignored content (ignore_fields / ignore_patterns /
ignore_paths), since cfgit never hashes or diffs it."""
from __future__ import annotations

import os
from pathlib import Path
import uuid

import pytest

from cfg.core.config import CollectionConfig, EnvConfig, HistoryConfig, ProjectConfig
from cfg.core.engine import RecordRef
from cfg.core.hashing import preserve_ignored
from cfg.interfaces import actions

from test_adapter_contract_live import _local_test_uri
from test_engine_safety import _engine

COLL = CollectionConfig(
    name="agent_configs",
    id_field="id",
    ignore_fields=("updated_at",),
    ignore_patterns=("instructions_backup_*",),
    ignore_paths=("meta.migrated_at",),
)
LIVE = {
    "id": "planner",
    "instructions": "v1",
    "updated_at": "live-ts",
    "instructions_backup_20261101": "old prompt",
    "meta": {"migrated_at": "2026-11-19", "owner": "ops"},
}
REF = RecordRef("agent_configs", "planner")


def test_helper_keeps_live_ignored_values_and_drops_payload_ones() -> None:
    payload = {"id": "planner", "instructions": "v2", "updated_at": "payload-ts",
               "instructions_backup_new": "x", "meta": {"owner": "ops2", "migrated_at": "payload"}}
    out = preserve_ignored(payload, LIVE, COLL)
    assert out == {
        "id": "planner",
        "instructions": "v2",
        "updated_at": "live-ts",
        "instructions_backup_20261101": "old prompt",
        "meta": {"owner": "ops2", "migrated_at": "2026-11-19"},
    }
    # an ignored nested path that live does not have is not created from the payload
    out = preserve_ignored({"id": "p", "meta": {"migrated_at": "x"}}, {"id": "p"}, COLL)
    assert out == {"id": "p", "meta": {}}


def test_full_doc_commit_without_ignored_fields_keeps_them() -> None:
    engine, adapter = _engine(collection=COLL, records={("agent_configs", "planner"): LIVE})
    engine.import_records(REF, message="seed")
    payload = {"id": "planner", "instructions": "v2", "meta": {"owner": "ops"}}
    preview = engine.commit_preview(REF, payload)
    assert [c["path"] for c in preview["changes"]] == ["instructions"]
    assert engine.commit(REF, payload, message="new prompt")["state"] == "committed"
    live = adapter.records[("agent_configs", "planner")]
    assert live["instructions_backup_20261101"] == "old prompt"
    assert live["meta"] == {"migrated_at": "2026-11-19", "owner": "ops"}
    assert live["updated_at"] == "live-ts"
    assert engine.status(REF)[0].state == "clean"


def test_bulk_and_import_from_keep_ignored_fields() -> None:
    engine, adapter = _engine(collection=COLL, records={("agent_configs", "planner"): LIVE})
    engine.import_records(REF, message="seed")
    actions.bulk_commit(engine, [{"record": "agent_configs:planner", "doc": {"id": "planner", "instructions": "v3"}}],
                        message="bulk")
    live = adapter.records[("agent_configs", "planner")]
    assert live["instructions"] == "v3" and live["instructions_backup_20261101"] == "old prompt"
    assert live["meta"]["migrated_at"] == "2026-11-19"


def _live_cycle(engine, read_live) -> None:
    engine.init()
    engine.import_records(REF, message="seed")
    payload = {"id": "planner", "instructions": "v2", "updated_at": "payload-ts",
               "instructions_backup_new": "x", "meta": {"owner": "ops"}}
    assert engine.commit(REF, payload, message="new prompt")["state"] == "committed"
    live = read_live()
    assert live["instructions"] == "v2"
    assert live["updated_at"] == "live-ts"
    assert live["instructions_backup_20261101"] == "old prompt"
    assert "instructions_backup_new" not in live
    assert live["meta"] == {"migrated_at": "2026-11-19", "owner": "ops"}
    assert engine.status(REF)[0].state == "clean"
    # a restore to the seed version also leaves ignored content alone
    engine.restore(REF, "@1", message="back")
    assert read_live()["instructions_backup_20261101"] == "old prompt"
    assert engine.status(REF)[0].state == "clean"


def test_live_mongo_preserves_ignored_content() -> None:
    uri = _local_test_uri(os.environ.get("CFGIT_TEST_MONGO_URI"))
    if not uri:
        pytest.skip("set CFGIT_TEST_MONGO_URI to a local replica set")
    pymongo = pytest.importorskip("pymongo")
    suffix = uuid.uuid4().hex[:10]
    db = f"cfgit_ign_{suffix}"
    coll = CollectionConfig(name="agent_configs", id_field="id", ignore_fields=("_id", "updated_at"),
                            ignore_patterns=COLL.ignore_patterns, ignore_paths=COLL.ignore_paths)
    project = ProjectConfig(name="ign", path=Path("/tmp/.cfg.toml"),
                            history=HistoryConfig(history_collection=f"h_{suffix}", heads_collection=f"hd_{suffix}"),
                            collections=(coll,), envs={"dev": EnvConfig(name="dev", database="mongo", uri=uri, db=db)})
    client = pymongo.MongoClient(uri)
    try:
        client[db]["agent_configs"].insert_one(dict(LIVE))
        engine = actions.engine_for_project(project, env_name="dev", author="t@example.com")
        _live_cycle(engine, lambda: client[db]["agent_configs"].find_one({"id": "planner"}, {"_id": 0}))
    finally:
        client.drop_database(db)


def test_live_postgres_preserves_ignored_content() -> None:
    uri = _local_test_uri(os.environ.get("CFGIT_TEST_POSTGRES_URI"))
    if not uri:
        pytest.skip("set CFGIT_TEST_POSTGRES_URI to a local Postgres")
    psycopg = pytest.importorskip("psycopg")
    from psycopg.types.json import Jsonb

    suffix = uuid.uuid4().hex[:10]
    table, history, heads = f"agent_configs_{suffix}", f"h_{suffix}", f"hd_{suffix}"
    coll = CollectionConfig(name=table, id_field="id", ignore_fields=COLL.ignore_fields,
                            ignore_patterns=COLL.ignore_patterns, ignore_paths=COLL.ignore_paths)
    project = ProjectConfig(name="ign", path=Path("/tmp/.cfg.toml"),
                            history=HistoryConfig(history_collection=history, heads_collection=heads),
                            collections=(coll,), envs={"dev": EnvConfig(name="dev", database="postgres", uri=uri, db="")})
    conn = psycopg.connect(uri, autocommit=True)

    def read_live():
        with conn.cursor() as cur:
            cur.execute(f'SELECT doc FROM "{table}" WHERE id = %s', ["planner"])
            return cur.fetchone()[0]

    global REF
    ref_before = REF
    REF = RecordRef(table, "planner")
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE TABLE "{table}" (id text PRIMARY KEY, doc jsonb NOT NULL)')
            cur.execute(f'INSERT INTO "{table}" (id, doc) VALUES (%s, %s)', ["planner", Jsonb(LIVE)])
        engine = actions.engine_for_project(project, env_name="dev", author="t@example.com")
        _live_cycle(engine, read_live)
    finally:
        REF = ref_before
        with conn.cursor() as cur:
            for name in (table, history, heads):
                cur.execute(f'DROP TABLE IF EXISTS "{name}"')
        conn.close()
