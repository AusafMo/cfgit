# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Concurrent writers against real databases. Each worker thread has its own Engine (as
separate CLI/MCP processes would), a barrier lines them up, and after every scenario the
history chain is checked end to end:

- seqs are contiguous from 1, exactly one open (valid_to = null) version, and it is the head
- every parent_oid is the previous version's oid
- the live doc hashes to the head oid (or is absent under a tombstone head)
- no lost updates: every write reported as committed is in history

Run with CFGIT_TEST_MONGO_URI (local replica set) and/or CFGIT_TEST_POSTGRES_URI.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import threading
import uuid

import pytest

from cfg.adapters.base import StaleHead, StaleLive
from cfg.core.config import CollectionConfig, EnvConfig, HistoryConfig, ProjectConfig
from cfg.core.engine import Engine, RecordRef
from cfg.core.hashing import hash_doc
from cfg.interfaces import actions

from test_adapter_contract_live import _local_test_uri

WORKERS = int(os.environ.get("CFGIT_RACE_WORKERS", "8"))
RETRYABLE = (StaleHead, StaleLive)


def _retryable(exc: Exception) -> bool:
    if isinstance(exc, RETRYABLE):
        return True
    text = f"{exc.__class__.__name__} {exc}".lower()
    # transaction write conflicts / unique-key races surface as driver errors
    return any(s in text for s in ("writeconflict", "write conflict", "duplicate key", "uniqueviolation",
                                   "serializ", "transienttransactionerror", "deadlock"))


# --- backends -------------------------------------------------------------------------------


class _Mongo:
    def __init__(self, uri: str):
        import pymongo

        self.suffix = uuid.uuid4().hex[:10]
        self.db_name = f"cfgit_race_{self.suffix}"
        self.client = pymongo.MongoClient(uri)
        self.coll = "flags"
        self.project = ProjectConfig(
            name="race",
            path=Path("/tmp/.cfg.toml"),
            history=HistoryConfig(history_collection=f"h_{self.suffix}", heads_collection=f"hd_{self.suffix}"),
            collections=(CollectionConfig(name=self.coll, id_field="id", ignore_fields=("_id",)),),
            envs={
                "dev": EnvConfig(name="dev", database="mongo", uri=uri, db=self.db_name),
                "prod": EnvConfig(name="prod", database="mongo", uri=uri, db=self.db_name + "_p"),
            },
        )

    def seed(self, record_id: str, doc: dict, env: str = "dev") -> None:
        db = self.db_name if env == "dev" else self.db_name + "_p"
        self.client[db][self.coll].insert_one({"id": record_id, **doc})

    def live(self, record_id: str, env: str = "dev") -> list[dict]:
        db = self.db_name if env == "dev" else self.db_name + "_p"
        return list(self.client[db][self.coll].find({"id": record_id}, {"_id": 0}))

    def close(self) -> None:
        self.client.drop_database(self.db_name)
        self.client.drop_database(self.db_name + "_p")


class _Postgres:
    def __init__(self, uri: str):
        import psycopg
        from psycopg.types.json import Jsonb

        self.Jsonb = Jsonb
        self.suffix = uuid.uuid4().hex[:10]
        self.coll = f"flags_{self.suffix}"
        self.conn = psycopg.connect(uri, autocommit=True)
        with self.conn.cursor() as cur:
            # no primary key on purpose: cfgit's own guards must prevent duplicate live rows
            cur.execute(f'CREATE TABLE "{self.coll}" (id text NOT NULL, doc jsonb NOT NULL)')
        self.tables = [self.coll, f"h_{self.suffix}", f"hd_{self.suffix}"]
        self.project = ProjectConfig(
            name="race",
            path=Path("/tmp/.cfg.toml"),
            history=HistoryConfig(history_collection=f"h_{self.suffix}", heads_collection=f"hd_{self.suffix}"),
            collections=(CollectionConfig(name=self.coll, id_field="id"),),
            envs={"dev": EnvConfig(name="dev", database="postgres", uri=uri, db="")},
        )

    def seed(self, record_id: str, doc: dict, env: str = "dev") -> None:
        with self.conn.cursor() as cur:
            cur.execute(f'INSERT INTO "{self.coll}" (id, doc) VALUES (%s, %s)',
                        [record_id, self.Jsonb({"id": record_id, **doc})])

    def live(self, record_id: str, env: str = "dev") -> list[dict]:
        with self.conn.cursor() as cur:
            cur.execute(f'SELECT doc FROM "{self.coll}" WHERE id = %s', [record_id])
            return [row[0] for row in cur.fetchall()]

    def close(self) -> None:
        with self.conn.cursor() as cur:
            for name in self.tables:
                cur.execute(f'DROP TABLE IF EXISTS "{name}"')
        self.conn.close()


@pytest.fixture(params=["mongo", "postgres"])
def backend(request):
    if request.param == "mongo":
        uri = _local_test_uri(os.environ.get("CFGIT_TEST_MONGO_URI"))
        if not uri:
            pytest.skip("set CFGIT_TEST_MONGO_URI to a local replica set")
        pytest.importorskip("pymongo")
        b = _Mongo(uri)
    else:
        uri = _local_test_uri(os.environ.get("CFGIT_TEST_POSTGRES_URI"))
        if not uri:
            pytest.skip("set CFGIT_TEST_POSTGRES_URI to a local Postgres")
        pytest.importorskip("psycopg")
        b = _Postgres(uri)
    engine = _engine(b)
    engine.init()
    if b.project.envs.get("prod"):
        _engine(b, "prod").init()
    try:
        yield b
    finally:
        b.close()


def _engine(b, env: str = "dev", author: str = "race@example.com") -> Engine:
    return actions.engine_for_project(b.project, env_name=env, author=author)


def _race(fn, n: int = WORKERS) -> list:
    barrier = threading.Barrier(n)

    def run(i: int):
        barrier.wait()
        try:
            return ("ok", fn(i))
        except Exception as exc:  # noqa: BLE001
            return ("err", exc)

    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(run, range(n)))


def _with_retry(fn, attempts: int = 40):
    for _ in range(attempts):
        try:
            result = fn()
        except Exception as exc:  # noqa: BLE001
            if _retryable(exc):
                continue
            raise
        if isinstance(result, tuple):
            result = result[0]
        if result.get("state") in {"changed_outside_cfgit", "stale_base"}:
            continue  # another writer landed between our read and write; rebuild and retry
        return result
    raise AssertionError("did not converge")


def _check_chain(b, record_id: str, env: str = "dev") -> list[dict]:
    engine = _engine(b, env)
    ref = RecordRef(b.coll, record_id)
    rows = engine.adapter.query_history(collection=b.coll, record_id=record_id, limit=None, order="asc", with_doc=True)
    seqs = [r["seq"] for r in rows]
    assert seqs == list(range(1, len(rows) + 1)), f"seq gap/dup: {seqs}"
    open_rows = [r for r in rows if r.get("valid_to") is None]
    assert len(open_rows) == 1 and open_rows[0]["seq"] == rows[-1]["seq"], "exactly the head is open"
    for prev, cur in zip(rows, rows[1:]):
        assert cur["parent_oid"] == prev["oid"], f"broken parent chain at seq {cur['seq']}"
    head = engine.adapter.get_head(b.coll, record_id)
    assert head["seq"] == rows[-1]["seq"] and head["oid"] == rows[-1]["oid"]
    live = b.live(record_id, env)
    assert len(live) <= 1, f"duplicate live rows: {live}"
    if head.get("op") == "delete":
        assert live == []
        assert engine.status(ref)[0].state == "deleted"
    else:
        assert len(live) == 1
        coll = engine.config.collection(b.coll)
        assert hash_doc(live[0], coll) == head["oid"], "live does not match head"
        assert engine.status(ref)[0].state == "clean"
    return rows


# --- scenarios ------------------------------------------------------------------------------


def test_concurrent_list_appends_lose_nothing(backend) -> None:
    b = backend
    b.seed("router", {"orgs": []})
    _engine(b).import_records(RecordRef(b.coll, "router"), message="seed")

    def worker(i: int):
        eng = _engine(b, author=f"w{i}@example.com")
        return _with_retry(lambda: actions.set_fields(
            eng, f"{b.coll}:router", actions.parse_assignments([f"orgs+=org{i}"]), message=f"add org{i}"
        ))

    outcomes = _race(worker)
    assert all(kind == "ok" for kind, _ in outcomes), outcomes
    rows = _check_chain(b, "router")
    assert sorted(b.live("router")[0]["orgs"]) == sorted(f"org{i}" for i in range(WORKERS))
    assert len(rows) == WORKERS + 1


def test_concurrent_list_add_and_remove(backend) -> None:
    b = backend
    b.seed("router", {"orgs": [f"org{i}" for i in range(WORKERS)]})
    _engine(b).import_records(RecordRef(b.coll, "router"), message="seed")

    def worker(i: int):
        eng = _engine(b)
        op = f"orgs-=org{i}" if i % 2 == 0 else f"orgs+=new{i}"
        return _with_retry(lambda: actions.set_fields(eng, f"{b.coll}:router", actions.parse_assignments([op]), message=op))

    outcomes = _race(worker)
    assert all(kind == "ok" for kind, _ in outcomes), outcomes
    _check_chain(b, "router")
    expected = {f"org{i}" for i in range(WORKERS) if i % 2} | {f"new{i}" for i in range(WORKERS) if i % 2}
    assert set(b.live("router")[0]["orgs"]) == expected


def test_concurrent_full_commits_without_retry_never_corrupt(backend) -> None:
    b = backend
    b.seed("router", {"v": 0})
    _engine(b).import_records(RecordRef(b.coll, "router"), message="seed")

    def worker(i: int):
        return _engine(b).commit(RecordRef(b.coll, "router"), {"id": "router", "v": i + 1}, message=f"v{i + 1}")

    outcomes = _race(worker)
    committed = [res for kind, res in outcomes if kind == "ok" and res.get("state") == "committed"]
    refused = [res for kind, res in outcomes if kind == "err" or res.get("state") != "committed"]
    for kind, res in outcomes:
        if kind == "err":
            assert _retryable(res), f"unexpected error: {res!r}"
    assert committed, "at least one writer must win"
    rows = _check_chain(b, "router")
    assert len(rows) == 1 + len(committed)
    assert len(committed) + len(refused) == WORKERS


def test_concurrent_add_creates_exactly_one(backend) -> None:
    b = backend

    def worker(i: int):
        return _engine(b).add(RecordRef(b.coll, "newflag"), {"owner": f"w{i}"}, message=f"add by w{i}")

    outcomes = _race(worker)
    added = [res for kind, res in outcomes if kind == "ok" and res.get("state") == "added"]
    assert len(added) == 1, outcomes
    for kind, res in outcomes:
        if kind == "err":
            assert _retryable(res) or "already exists" in str(res) or res.__class__.__name__ == "AmbiguousConfig", repr(res)
    rows = _check_chain(b, "newflag")
    assert len(rows) == 1
    assert len(b.live("newflag")) == 1


def test_rm_racing_commits(backend) -> None:
    b = backend
    b.seed("router", {"v": 0})
    _engine(b).import_records(RecordRef(b.coll, "router"), message="seed")

    def worker(i: int):
        eng = _engine(b)
        ref = RecordRef(b.coll, "router")
        if i == 0:
            return eng.rm(ref, message="remove")
        return eng.commit(ref, {"id": "router", "v": i}, message=f"v{i}")

    outcomes = _race(worker)
    for kind, res in outcomes:
        if kind == "err":
            assert _retryable(res) or res.__class__.__name__ == "NoSuchConfig", repr(res)
    _check_chain(b, "router")


def test_bulk_commit_racing_single_commits(backend) -> None:
    b = backend
    ids = [f"r{i}" for i in range(6)]
    for rid in ids:
        b.seed(rid, {"v": 0})
    _engine(b).import_records(None, message="seed")

    def worker(i: int):
        eng = _engine(b)
        if i == 0:
            return eng.commit_many([(RecordRef(b.coll, rid), {"id": rid, "v": 100}) for rid in ids], message="bulk")
        rid = ids[i % len(ids)]
        return eng.commit(RecordRef(b.coll, rid), {"id": rid, "v": i}, message=f"single {i}")

    outcomes = _race(worker)
    for kind, res in outcomes:
        if kind == "err":
            assert _retryable(res), repr(res)
    for rid in ids:
        _check_chain(b, rid)


def test_restore_racing_commits(backend) -> None:
    b = backend
    b.seed("router", {"v": 0})
    eng0 = _engine(b)
    eng0.import_records(RecordRef(b.coll, "router"), message="seed")
    eng0.commit(RecordRef(b.coll, "router"), {"id": "router", "v": 1}, message="v1")

    def worker(i: int):
        eng = _engine(b)
        ref = RecordRef(b.coll, "router")
        if i % 2 == 0:
            return eng.restore(ref, "@1", message="back to seed")
        return eng.commit(ref, {"id": "router", "v": 10 + i}, message="edit")

    outcomes = _race(worker)
    for kind, res in outcomes:
        if kind == "err":
            assert _retryable(res), repr(res)
    _check_chain(b, "router")


def test_promote_racing_target_edits(backend) -> None:
    b = backend
    if "prod" not in b.project.envs:
        pytest.skip("promote race runs on the two-env Mongo backend")
    b.seed("router", {"mode": "percent", "percent": 50}, env="dev")
    b.seed("router", {"mode": "off"}, env="prod")
    _engine(b, "dev").import_records(RecordRef(b.coll, "router"), message="seed")
    _engine(b, "prod").import_records(RecordRef(b.coll, "router"), message="seed")

    def worker(i: int):
        target = _engine(b, "prod")
        if i % 2 == 0:
            return actions.promote(target, f"{b.coll}:router", from_env="dev", message="ship")
        return target.commit(RecordRef(b.coll, "router"), {"id": "router", "mode": f"hand{i}"}, message="hand edit")

    outcomes = _race(worker)
    for kind, res in outcomes:
        if kind == "err":
            assert _retryable(res), repr(res)
    rows = _check_chain(b, "router", env="prod")
    promoted = [r for r in rows if (r.get("meta") or {}).get("promoted_from")]
    for r in promoted:
        assert r["meta"]["promoted_from"]["env"] == "dev"
