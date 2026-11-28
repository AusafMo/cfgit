# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Issue #51 against real databases: BSON types survive export -> import, and a `$date`
written into Postgres jsonb reads back clean (no phantom drift)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import uuid

import pytest

from cfg.core.config import CollectionConfig, EnvConfig, HistoryConfig, ProjectConfig
from cfg.core.engine import RecordRef, TypeChangeBlocked
from cfg.interfaces import actions

from test_adapter_contract_live import _engine, _local_test_uri

WHEN = datetime(2026, 11, 19, 8, 30, 0, 123000, tzinfo=timezone.utc)


def test_live_mongo_round_trip_keeps_bson_types() -> None:
    uri = _local_test_uri(os.environ.get("CFGIT_TEST_MONGO_URI"))
    if not uri:
        pytest.skip("set CFGIT_TEST_MONGO_URI to a local replica set")
    pymongo = pytest.importorskip("pymongo")
    from bson import Decimal128, ObjectId

    suffix = uuid.uuid4().hex[:10]
    db_name = f"cfgit_types_{suffix}"
    project = ProjectConfig(
        name="mongo-types",
        path=Path("/tmp/.cfg.toml"),
        history=HistoryConfig(history_collection=f"history_{suffix}", heads_collection=f"heads_{suffix}"),
        collections=(CollectionConfig(name="widgets", id_field="id", ignore_fields=("_id",)),),
        envs={"dev": EnvConfig(name="dev", database="mongo", uri=uri, db=db_name)},
    )
    client = pymongo.MongoClient(uri, tz_aware=True)
    owner = ObjectId()
    ref = RecordRef("widgets", "alpha")
    try:
        client[db_name]["widgets"].insert_one({
            "id": "alpha",
            "value": 1,
            "meta": {"migrated_at": WHEN, "price": Decimal128("1.50"), "owner": owner},
        })
        engine = _engine(project)
        engine.init()
        engine.import_records(ref, message="seed")

        wire = json.loads(json.dumps(actions.to_json(engine.export_records(ref))))
        wire["items"][0]["doc"]["value"] = 2
        result, _ = actions.import_from_file(engine, wire, message="restore from export")
        assert result["state"] == "committed", result

        live = client[db_name]["widgets"].find_one({"id": "alpha"})
        assert live["value"] == 2
        assert live["meta"]["migrated_at"] == WHEN
        assert live["meta"]["price"] == Decimal128("1.50")
        assert live["meta"]["owner"] == owner
        assert engine.status(ref)[0].state == "clean"

        stringly = json.loads(json.dumps(wire["items"][0]["doc"]))
        stringly["meta"]["migrated_at"] = "2026-11-19T08:30:00.123Z"
        stringly["value"] = 3
        with pytest.raises(TypeChangeBlocked):
            engine.commit(ref, stringly, message="would stringify")
        assert client[db_name]["widgets"].find_one({"id": "alpha"})["meta"]["migrated_at"] == WHEN
    finally:
        client.drop_database(db_name)


def test_live_postgres_date_reads_back_clean() -> None:
    uri = _local_test_uri(os.environ.get("CFGIT_TEST_POSTGRES_URI"))
    if not uri:
        pytest.skip("set CFGIT_TEST_POSTGRES_URI to a local Postgres")
    psycopg = pytest.importorskip("psycopg")
    json_types = pytest.importorskip("psycopg.types.json")

    suffix = uuid.uuid4().hex[:10]
    table, history, heads = f"widgets_{suffix}", f"history_{suffix}", f"heads_{suffix}"
    project = ProjectConfig(
        name="postgres-types",
        path=Path("/tmp/.cfg.toml"),
        history=HistoryConfig(history_collection=history, heads_collection=heads),
        collections=(CollectionConfig(name=table, id_field="id"),),
        envs={"dev": EnvConfig(name="dev", database="postgres", uri=uri, db="")},
    )
    conn = psycopg.connect(uri, autocommit=True)
    ref = RecordRef(table, "alpha")
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE TABLE "{table}" (id text PRIMARY KEY, doc jsonb NOT NULL)')
            cur.execute(f'INSERT INTO "{table}" (id, doc) VALUES (%s, %s)',
                        ["alpha", json_types.Jsonb({"id": "alpha", "value": 1})])
        engine = _engine(project)
        engine.init()
        engine.import_records(ref, message="seed")
        doc = {"id": "alpha", "value": 1, "meta": {"at": {"$date": "2026-11-19T08:30:00.123456+00:00"}}}
        assert engine.commit(ref, doc, message="add date")["state"] == "committed"
        assert engine.status(ref)[0].state == "clean"
    finally:
        with conn.cursor() as cur:
            for name in (table, history, heads):
                cur.execute(f'DROP TABLE IF EXISTS "{name}"')
        conn.close()


def test_live_mongo_binary_uuid_promote_and_timestamps() -> None:
    uri = _local_test_uri(os.environ.get("CFGIT_TEST_MONGO_URI"))
    if not uri:
        pytest.skip("set CFGIT_TEST_MONGO_URI to a local replica set")
    pymongo = pytest.importorskip("pymongo")
    from bson import Binary
    import uuid as _uuid

    suffix = uuid.uuid4().hex[:10]
    db_dev, db_prod = f"cfgit_bin_{suffix}", f"cfgit_bin_{suffix}_p"
    project = ProjectConfig(
        name="mongo-bin",
        path=Path("/tmp/.cfg.toml"),
        history=HistoryConfig(history_collection=f"history_{suffix}", heads_collection=f"heads_{suffix}"),
        # _id hashed on purpose (default ignore_fields), the case promote used to leave drifted
        collections=(CollectionConfig(name="widgets", id_field="id"),),
        envs={
            "dev": EnvConfig(name="dev", database="mongo", uri=uri, db=db_dev),
            "prod": EnvConfig(name="prod", database="mongo", uri=uri, db=db_prod),
        },
    )
    client = pymongo.MongoClient(uri)
    ref = RecordRef("widgets", "alpha")
    blob, uid = Binary(b"\x00\x01\x02"), Binary(_uuid.uuid4().bytes, 4)
    try:
        client[db_dev]["widgets"].insert_one({"id": "alpha", "v": 1, "blob": blob, "uid": uid})
        client[db_prod]["widgets"].insert_one({"id": "alpha", "v": 0, "blob": blob, "uid": uid})
        dev, prod = _engine(project), actions.engine_for_project(project, env_name="prod", author="ops@example.com")
        dev.init()
        prod.init()
        dev.import_records(ref, message="seed")
        prod.import_records(ref, message="seed")

        wire = json.loads(json.dumps(actions.to_json(dev.export_records(ref))))
        wire["items"][0]["doc"]["v"] = 2
        result, _ = actions.import_from_file(dev, wire, message="roundtrip")
        assert result["state"] == "committed", result
        live = client[db_dev]["widgets"].find_one({"id": "alpha"})
        assert bytes(live["blob"]) == bytes(blob) and live["uid"] == uid and live["uid"].subtype == 4
        assert dev.status(ref)[0].state == "clean"

        promoted, _ = actions.promote(prod, "widgets:alpha", from_env="dev", message="ship")
        assert promoted["state"] == "committed", promoted
        assert prod.status(ref)[0].state == "clean"
        assert client[db_prod]["widgets"].find_one({"id": "alpha"})["v"] == 2

        entry = dev.log(ref)[0]
        assert entry["recorded_at"].tzinfo is not None
        assert actions.to_json(dev.status(ref)[0])["last_changed_at"].endswith("+00:00")
    finally:
        client.drop_database(db_dev)
        client.drop_database(db_prod)


def test_live_mongo_show_edit_commit_round_trips_like_an_agent() -> None:
    """The MCP read-modify-write loop: cfg_show =live -> edit one field -> cfg_commit with
    expected_live_oid. `show` must hand back Extended JSON so no stored type changes."""
    uri = _local_test_uri(os.environ.get("CFGIT_TEST_MONGO_URI"))
    if not uri:
        pytest.skip("set CFGIT_TEST_MONGO_URI to a local replica set")
    pymongo = pytest.importorskip("pymongo")
    from bson import Decimal128, ObjectId

    suffix = uuid.uuid4().hex[:10]
    db_name = f"cfgit_rmw_{suffix}"
    project = ProjectConfig(
        name="mongo-rmw",
        path=Path("/tmp/.cfg.toml"),
        history=HistoryConfig(history_collection=f"history_{suffix}", heads_collection=f"heads_{suffix}"),
        collections=(CollectionConfig(name="widgets", id_field="id"),),
        envs={"dev": EnvConfig(name="dev", database="mongo", uri=uri, db=db_name)},
    )
    client = pymongo.MongoClient(uri, tz_aware=True)
    owner = ObjectId()
    try:
        client[db_name]["widgets"].insert_one({
            "id": "alpha", "value": 1, "starts_at": WHEN, "price": Decimal128("1.50"), "owner": owner,
        })
        engine = _engine(project)
        engine.init()
        engine.import_records(RecordRef("widgets", "alpha"), message="seed")

        def call(name: str, payload: dict) -> dict:
            return json.loads(json.dumps(actions.envelope(actions.run_named_action, name, engine, payload)))

        shown = call("show", {"record": "widgets:alpha", "ref": "=live"})
        doc = shown["data"]["doc"]
        assert doc["starts_at"] == {"$date": "2026-11-19T08:30:00.123000Z"} and doc["owner"] == {"$oid": str(owner)}
        doc["value"] = 2
        result = call("commit", {"record": "widgets:alpha", "doc": doc, "message": "agent edit",
                                 "expected_live_oid": shown["data"]["oid"]})
        assert result["status"] == "ok" and result["data"]["state"] == "committed", result

        live = client[db_name]["widgets"].find_one({"id": "alpha"})
        assert live["value"] == 2 and live["starts_at"] == WHEN
        assert live["price"] == Decimal128("1.50") and live["owner"] == owner
        assert call("status", {"record": "widgets:alpha"})["data"][0]["state"] == "clean"
    finally:
        client.drop_database(db_name)
