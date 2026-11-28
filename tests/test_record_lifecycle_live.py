# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Issue #45 against real databases: add -> rm -> restore -> add, all transactional."""
from __future__ import annotations

import os
from pathlib import Path
import uuid

import pytest

from cfg.core.config import CollectionConfig, EnvConfig, HistoryConfig, ProjectConfig
from cfg.core.engine import RecordRef

from test_adapter_contract_live import _engine, _local_test_uri


def _cycle(engine, ref: RecordRef, read_live) -> None:
    assert engine.add(ref, {"mode": "on"}, message="create")["seq"] == 1
    assert read_live()["mode"] == "on"
    assert engine.status(ref)[0].state == "clean"
    with pytest.raises(ValueError, match="already exists"):
        engine.add(ref, {"mode": "off"}, message="dup")

    assert engine.rm(ref, message="remove")["state"] == "deleted"
    assert read_live() is None
    assert engine.status(ref)[0].state == "deleted"

    assert engine.restore(ref, "@1", message="undo rm")["state"] == "restored_deleted"
    assert read_live()["mode"] == "on"
    assert engine.status(ref)[0].state == "clean"

    engine.rm(ref, message="remove again")
    assert engine.add(ref, {"mode": "off"}, message="recreate")["seq"] == 5
    assert engine.status(ref)[0].state == "clean"
    assert [row["op"] for row in engine.log(ref)] == ["add", "delete", "restore", "delete", "add"]


def test_live_mongo_add_rm_restore() -> None:
    uri = _local_test_uri(os.environ.get("CFGIT_TEST_MONGO_URI"))
    if not uri:
        pytest.skip("set CFGIT_TEST_MONGO_URI to a local replica set")
    pymongo = pytest.importorskip("pymongo")
    suffix = uuid.uuid4().hex[:10]
    db_name = f"cfgit_lifecycle_{suffix}"
    # _id deliberately NOT ignored: add must assign it up front so the record stays clean
    project = ProjectConfig(
        name="mongo-lifecycle",
        path=Path("/tmp/.cfg.toml"),
        history=HistoryConfig(history_collection=f"history_{suffix}", heads_collection=f"heads_{suffix}"),
        collections=(CollectionConfig(name="flags", id_field="name", live_when={"active": True}),),
        envs={"dev": EnvConfig(name="dev", database="mongo", uri=uri, db=db_name)},
    )
    client = pymongo.MongoClient(uri)
    try:
        engine = _engine(project)
        engine.init()
        _cycle(
            engine,
            RecordRef("flags", "new_router"),
            lambda: client[db_name]["flags"].find_one({"name": "new_router", "active": True}),
        )
    finally:
        client.drop_database(db_name)


def test_live_postgres_add_rm_restore() -> None:
    uri = _local_test_uri(os.environ.get("CFGIT_TEST_POSTGRES_URI"))
    if not uri:
        pytest.skip("set CFGIT_TEST_POSTGRES_URI to a local Postgres")
    psycopg = pytest.importorskip("psycopg")
    suffix = uuid.uuid4().hex[:10]
    table, history, heads = f"flags_{suffix}", f"history_{suffix}", f"heads_{suffix}"
    project = ProjectConfig(
        name="postgres-lifecycle",
        path=Path("/tmp/.cfg.toml"),
        history=HistoryConfig(history_collection=history, heads_collection=heads),
        collections=(CollectionConfig(name=table, id_field="id"),),
        envs={"dev": EnvConfig(name="dev", database="postgres", uri=uri, db="")},
    )
    conn = psycopg.connect(uri, autocommit=True)

    def read_live():
        with conn.cursor() as cur:
            cur.execute(f'SELECT doc FROM "{table}" WHERE id = %s', ["new_router"])
            row = cur.fetchone()
        return row[0] if row else None

    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE TABLE "{table}" (id text PRIMARY KEY, doc jsonb NOT NULL)')
        engine = _engine(project)
        engine.init()
        _cycle(engine, RecordRef(table, "new_router"), read_live)
    finally:
        with conn.cursor() as cur:
            for name in (table, history, heads):
                cur.execute(f'DROP TABLE IF EXISTS "{name}"')
        conn.close()
