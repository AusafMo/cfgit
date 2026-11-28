# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""A commit whose acknowledgement is lost (the connection dies mid-COMMIT) must never be
reported wrongly: cfgit reads its own history row back and says committed or not, or
`commit_unknown` when it can't tell. Run against real databases."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import uuid

import pytest

from cfg.adapters.base import CommitOutcomeUnknown
from cfg.core.config import CollectionConfig, EnvConfig, HistoryConfig, NotifyConfig, ProjectConfig
from cfg.core.engine import RecordRef
from cfg.interfaces import actions

from test_adapter_contract_live import _engine, _local_test_uri

REF_ID = "router"


# --- Mongo ----------------------------------------------------------------------------------


@pytest.fixture()
def mongo():
    uri = _local_test_uri(os.environ.get("CFGIT_TEST_MONGO_URI"))
    if not uri:
        pytest.skip("set CFGIT_TEST_MONGO_URI to a local replica set")
    pymongo = pytest.importorskip("pymongo")
    suffix = uuid.uuid4().hex[:10]
    db_name = f"cfgit_outcome_{suffix}"
    project = ProjectConfig(
        name="mongo-outcome",
        path=Path("/tmp/.cfg.toml"),
        history=HistoryConfig(history_collection=f"history_{suffix}", heads_collection=f"heads_{suffix}"),
        collections=(CollectionConfig(name="flags", id_field="id", ignore_fields=("_id",)),),
        envs={"dev": EnvConfig(name="dev", database="mongo", uri=uri, db=db_name,
                               notify=NotifyConfig(webhook="http://unused.invalid"))},
    )
    client = pymongo.MongoClient(uri)
    client[db_name]["flags"].insert_one({"id": REF_ID, "v": 1})
    engine = _engine(project)
    engine.init()
    engine.import_records(RecordRef("flags", REF_ID), message="seed")
    try:
        yield engine, client[db_name], f"history_{suffix}"
    finally:
        client.drop_database(db_name)


def _lost_ack():
    from pymongo.errors import ConnectionFailure

    exc = ConnectionFailure("connection closed during commitTransaction")
    exc._add_error_label("UnknownTransactionCommitResult")
    return exc


def test_mongo_lost_ack_after_the_commit_landed_reports_committed(mongo, monkeypatch) -> None:
    from pymongo.client_session import ClientSession

    engine, db, history = mongo
    real_commit = ClientSession.commit_transaction
    calls = {"n": 0}

    def commit_then_drop(self):
        calls["n"] += 1
        if calls["n"] == 1:
            real_commit(self)  # it lands on the server ...
        raise _lost_ack()  # ... but the acknowledgement never comes back (every retry too)

    monkeypatch.setattr(ClientSession, "commit_transaction", commit_then_drop)
    sent = []
    engine.notifier = sent.append
    result = engine.commit(RecordRef("flags", REF_ID), {"id": REF_ID, "v": 2}, message="bump")
    monkeypatch.undo()

    assert result["state"] == "committed" and result["seq"] == 2
    assert db["flags"].find_one({"id": REF_ID})["v"] == 2
    assert db[history].count_documents({"record_id": REF_ID, "seq": 2}) == 1
    assert engine.status(RecordRef("flags", REF_ID))[0].state == "clean"
    assert len(sent) == 1


def test_mongo_lost_ack_when_nothing_landed_raises_and_a_retry_is_safe(mongo, monkeypatch) -> None:
    from pymongo.client_session import ClientSession
    from pymongo.errors import ConnectionFailure

    engine, db, history = mongo

    def drop(self):
        raise _lost_ack()

    monkeypatch.setattr(ClientSession, "commit_transaction", drop)
    with pytest.raises(ConnectionFailure):
        engine.commit(RecordRef("flags", REF_ID), {"id": REF_ID, "v": 2}, message="bump")
    monkeypatch.undo()

    assert db["flags"].find_one({"id": REF_ID})["v"] == 1
    assert db[history].count_documents({"record_id": REF_ID}) == 1
    assert engine.commit(RecordRef("flags", REF_ID), {"id": REF_ID, "v": 2}, message="bump")["seq"] == 2


def test_mongo_unverifiable_commit_is_commit_unknown_in_the_envelope(mongo, monkeypatch) -> None:
    from pymongo.client_session import ClientSession
    from pymongo.collection import Collection
    from pymongo.errors import ServerSelectionTimeoutError

    engine, db, history = mongo
    real_find_one = Collection.find_one

    committing = {"on": False}

    def drop(self):
        committing["on"] = True  # the store goes away from here on
        raise _lost_ack()

    def history_down(self, *args, **kwargs):
        if committing["on"] and self.name == history:
            raise ServerSelectionTimeoutError("no primary")
        return real_find_one(self, *args, **kwargs)

    monkeypatch.setattr(ClientSession, "commit_transaction", drop)
    monkeypatch.setattr(Collection, "find_one", history_down)
    with pytest.raises(CommitOutcomeUnknown):
        engine.commit(RecordRef("flags", REF_ID), {"id": REF_ID, "v": 2}, message="bump")
    committing["on"] = False
    envelope = actions.envelope(actions.run_named_action, "commit", engine,
                                {"record": f"flags:{REF_ID}", "doc": {"id": REF_ID, "v": 3}, "message": "m"},
                                record=f"flags:{REF_ID}")
    monkeypatch.undo()
    assert envelope["status"] == "commit_unknown"
    assert envelope["data"]["records"][0]["seq"] == 2
    assert "cfg log flags:router" in " ".join(envelope["next"]["commands"])


# --- Postgres -------------------------------------------------------------------------------


@pytest.fixture()
def postgres():
    uri = _local_test_uri(os.environ.get("CFGIT_TEST_POSTGRES_URI"))
    if not uri:
        pytest.skip("set CFGIT_TEST_POSTGRES_URI to a local Postgres")
    psycopg = pytest.importorskip("psycopg")
    suffix = uuid.uuid4().hex[:10]
    table, history, heads = f"flags_{suffix}", f"history_{suffix}", f"heads_{suffix}"
    project = ProjectConfig(
        name="postgres-outcome",
        path=Path("/tmp/.cfg.toml"),
        history=HistoryConfig(history_collection=history, heads_collection=heads),
        collections=(CollectionConfig(name=table, id_field="id"),),
        envs={"dev": EnvConfig(name="dev", database="postgres", uri=uri, db="")},
    )
    conn = psycopg.connect(uri, autocommit=True)
    with conn.cursor() as cur:
        cur.execute(f'CREATE TABLE "{table}" (id text PRIMARY KEY, doc jsonb NOT NULL)')
        cur.execute(f"""INSERT INTO "{table}" VALUES (%s, '{{"id": "{REF_ID}", "v": 1}}')""", [REF_ID])
    engine = _engine(project)
    engine.init()
    engine.import_records(RecordRef(table, REF_ID), message="seed")

    def scalar(sql: str):
        with conn.cursor() as cur:
            cur.execute(sql)
            return cur.fetchone()[0]

    try:
        yield engine, table, history, scalar
    finally:
        with conn.cursor() as cur:
            for name in (table, history, heads):
                cur.execute(f'DROP TABLE IF EXISTS "{name}"')
        conn.close()


class _DropAtCommit:
    """Stands in for the adapter's connection: runs everything for real, but makes the
    transaction's COMMIT look like the connection died (after or instead of committing)."""

    def __init__(self, real, *, land: bool) -> None:
        self._real = real
        self._land = land

    def __getattr__(self, name):
        return getattr(self._real, name)

    @contextmanager
    def transaction(self):
        import psycopg

        tx = self._real.transaction()
        tx.__enter__()
        try:
            yield
        except BaseException as exc:
            tx.__exit__(type(exc), exc, exc.__traceback__)
            raise
        if self._land:
            tx.__exit__(None, None, None)  # commits
        else:
            tx.__exit__(RuntimeError, RuntimeError("drop"), None)  # rolls back
        raise psycopg.OperationalError("server closed the connection unexpectedly")


def test_postgres_lost_ack_after_the_commit_landed_reports_committed(postgres) -> None:
    engine, table, history, scalar = postgres
    engine.adapter.conn = _DropAtCommit(engine.adapter.conn, land=True)
    result = engine.commit(RecordRef(table, REF_ID), {"id": REF_ID, "v": 2}, message="bump")
    assert result["state"] == "committed" and result["seq"] == 2
    assert scalar(f"""SELECT doc->>'v' FROM "{table}" WHERE id = '{REF_ID}'""") == "2"
    assert scalar(f"""SELECT count(*) FROM "{history}" WHERE record_id = '{REF_ID}' AND seq = 2""") == 1
    assert engine.status(RecordRef(table, REF_ID))[0].state == "clean"


def test_postgres_lost_ack_when_nothing_landed_raises_and_a_retry_is_safe(postgres) -> None:
    import psycopg

    engine, table, history, scalar = postgres
    real = engine.adapter.conn
    engine.adapter.conn = _DropAtCommit(real, land=False)
    with pytest.raises(psycopg.OperationalError):
        engine.commit(RecordRef(table, REF_ID), {"id": REF_ID, "v": 2}, message="bump")
    assert scalar(f"""SELECT doc->>'v' FROM "{table}" WHERE id = '{REF_ID}'""") == "1"
    assert scalar(f"""SELECT count(*) FROM "{history}" WHERE record_id = '{REF_ID}'""") == 1
    assert engine.commit(RecordRef(table, REF_ID), {"id": REF_ID, "v": 2}, message="bump")["seq"] == 2


def test_mongo_write_concern_warning_follows_the_connection_string() -> None:
    uri = _local_test_uri(os.environ.get("CFGIT_TEST_MONGO_URI"))
    if not uri:
        pytest.skip("set CFGIT_TEST_MONGO_URI to a local replica set")
    pytest.importorskip("pymongo")
    from cfg.adapters.mongo import MongoAdapter

    def adapter_for(u: str) -> MongoAdapter:
        project = ProjectConfig(name="wc", path=Path("/tmp/.cfg.toml"), history=HistoryConfig(),
                                collections=(CollectionConfig(name="flags", id_field="id"),),
                                envs={"dev": EnvConfig(name="dev", database="mongo", uri=u, db="cfgit_wc_probe")})
        return MongoAdapter(project=project, env_name="dev")

    joiner = "&" if "?" in uri else "?"
    assert "w:1" in adapter_for(f"{uri}{joiner}w=1").write_concern_warning()
    assert adapter_for(f"{uri}{joiner}w=majority").write_concern_warning() is None
