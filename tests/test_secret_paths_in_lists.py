# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""`secret_fields` / `ignore_paths` through a list of sub-documents (`endpoints[].auth.key`).

The secret refusal and `cfg doctor` print such paths, but stripping walked dicts only: a pasted
`endpoints[].x` stripped nothing, so the record stayed refused. Stripping, carrying the live value
back on a write, and keeping an ignored field's live value now share one path walk, so a version
written back never drops what history did not store.
"""
from __future__ import annotations

import os
from pathlib import Path
import uuid

import pytest

from cfg.core.config import CollectionConfig, EnvConfig, HistoryConfig, ProjectConfig, SecretsConfig
from cfg.core.engine import RecordRef, SecretBlocked
from cfg.core.hashing import hash_doc, preserve_ignored, stored_doc
from cfg.core.paths import carry_missing, drop_path, locations

from test_engine_safety import _engine

SECRETS = SecretsConfig(block_fields=("*api_key*",))


def _route(key_a: str | None = "sk-live-a", key_b: str | None = "sk-live-b") -> dict:
    return {
        "id": "r1",
        "endpoints": [
            {"name": "t2v", "auth": {"api_key": key_a}, "schema": {"openai_api_key": {"type": "string"}}},
            {"name": "i2v", "auth": {"api_key": key_b}},
        ],
    }


def test_a_path_with_brackets_names_the_field_in_every_list_element() -> None:
    doc = _route()
    assert locations(doc, "endpoints[].auth.api_key") == [
        ("endpoints", 0, "auth", "api_key"), ("endpoints", 1, "auth", "api_key")]
    drop_path(doc, "endpoints[].auth.api_key")
    assert doc["endpoints"][0]["auth"] == {} and doc["endpoints"][1]["auth"] == {}
    assert doc["endpoints"][0]["name"] == "t2v"                       # nothing else moved


def test_a_trailing_bracket_names_the_list_itself() -> None:
    doc = {"id": "m", "aliases": {"api_keys": ["fal/x", "fal/y"], "paths": ["x"]}}
    drop_path(doc, "aliases.api_keys[]")
    assert doc["aliases"] == {"paths": ["x"]}


def test_paths_without_brackets_behave_as_before() -> None:
    doc = {"id": "a", "provider_config": {"api_key": "k", "model": "m"}}
    drop_path(doc, "provider_config.api_key")
    assert doc == {"id": "a", "provider_config": {"model": "m"}}
    drop_path(doc, "nope.deeper")                                      # absent: no error, no change
    assert doc == {"id": "a", "provider_config": {"model": "m"}}


def test_history_and_hash_strip_the_field_in_every_element() -> None:
    coll = CollectionConfig(name="routes", id_field="id",
                            secret_fields=("endpoints[].auth.api_key", "endpoints[].schema.openai_api_key"))
    stored = stored_doc(_route(), coll)
    assert all("api_key" not in ep["auth"] for ep in stored["endpoints"])
    assert "openai_api_key" not in stored["endpoints"][0]["schema"]
    assert hash_doc(_route("a1", "b1"), coll) == hash_doc(_route("a2", "b2"), coll)


def test_import_is_no_longer_refused_once_the_printed_paths_are_pasted() -> None:
    records = {("routes", "r1"): _route()}
    plain = CollectionConfig(name="routes", id_field="id")
    engine, _ = _engine(collection=plain, records=dict(records), secrets=SECRETS)
    with pytest.raises(SecretBlocked) as refused:
        engine.import_records(RecordRef("routes", "r1"), message="m")
    assert '"endpoints[].auth.api_key"' in str(refused.value)

    pasted = CollectionConfig(name="routes", id_field="id",
                              secret_fields=("endpoints[].auth.api_key", "endpoints[].schema.openai_api_key"))
    engine, adapter = _engine(collection=pasted, records=dict(records), secrets=SECRETS)
    assert engine.import_records(RecordRef("routes", "r1"), message="m")[0]["state"] == "imported"
    assert "sk-live" not in str(adapter.history[-1]["doc"])


def test_a_commit_keeps_each_elements_live_secret() -> None:
    coll = CollectionConfig(name="routes", id_field="id",
                            secret_fields=("endpoints[].auth.api_key", "endpoints[].schema.openai_api_key"))
    engine, adapter = _engine(collection=coll, records={("routes", "r1"): _route()}, secrets=SECRETS)
    ref = RecordRef("routes", "r1")
    engine.import_records(ref, message="seed")
    new = _route(None, None)
    new["endpoints"][1]["name"] = "i2v-pro"
    del new["endpoints"][0]["auth"]["api_key"]                         # missing, and null on the other
    assert engine.commit(ref, new, message="rename")["state"] == "committed"
    live = adapter.records[("routes", "r1")]
    assert [ep["auth"]["api_key"] for ep in live["endpoints"]] == ["sk-live-a", "sk-live-b"]
    assert live["endpoints"][1]["name"] == "i2v-pro"


def test_carrying_never_invents_a_list_element() -> None:
    current, target = _route(), {"id": "r1", "endpoints": [{"name": "t2v", "auth": {}}]}
    carry_missing(target, current, "endpoints[].auth.api_key")
    assert target == {"id": "r1", "endpoints": [{"name": "t2v", "auth": {"api_key": "sk-live-a"}}]}


def test_an_ignored_path_in_a_list_keeps_its_live_value_per_element() -> None:
    coll = CollectionConfig(name="routes", id_field="id", ignore_paths=("endpoints[].stats",))
    current = {"id": "r1", "endpoints": [{"name": "a", "stats": {"n": 5}}, {"name": "b"}]}
    new = {"id": "r1", "endpoints": [{"name": "a2", "stats": {"n": 0}}, {"name": "b", "stats": {"n": 9}}]}
    out = preserve_ignored(new, current, coll)
    assert out["endpoints"] == [{"name": "a2", "stats": {"n": 5}}, {"name": "b"}]


def test_live_mongo_restore_keeps_secrets_inside_list_elements() -> None:
    from test_adapter_contract_live import _engine as live_engine, _local_test_uri

    uri = _local_test_uri(os.environ.get("CFGIT_TEST_MONGO_URI"))
    if not uri:
        pytest.skip("set CFGIT_TEST_MONGO_URI to a local replica set")
    pymongo = pytest.importorskip("pymongo")
    suffix = uuid.uuid4().hex[:10]
    db_name = f"cfgit_secret_lists_{suffix}"
    coll = CollectionConfig(name="routes", id_field="id", ignore_fields=("_id",),
                            secret_fields=("endpoints[].auth.api_key", "endpoints[].schema.openai_api_key"))
    project = ProjectConfig(
        name="secret-lists", path=Path("/tmp/.cfg.toml"),
        history=HistoryConfig(history_collection=f"history_{suffix}", heads_collection=f"heads_{suffix}"),
        collections=(coll,), secrets=SECRETS,
        envs={"dev": EnvConfig(name="dev", database="mongo", uri=uri, db=db_name)},
    )
    client = pymongo.MongoClient(uri)
    try:
        client[db_name]["routes"].insert_one(_route())
        engine = live_engine(project)
        engine.init()
        ref = RecordRef("routes", "r1")
        engine.import_records(ref, message="seed")
        history = list(client[db_name][f"history_{suffix}"].find({}))
        assert history and "sk-live" not in str(history)
        changed = _route(None, None)
        changed["endpoints"][0]["name"] = "t2v-fast"
        engine.commit(ref, changed, message="rename")
        engine.restore(ref, "@1", message="back")
        live = client[db_name]["routes"].find_one({"id": "r1"})
        assert [ep["auth"]["api_key"] for ep in live["endpoints"]] == ["sk-live-a", "sk-live-b"]
        assert live["endpoints"][0]["schema"] == {"openai_api_key": {"type": "string"}}
        assert live["endpoints"][0]["name"] == "t2v"
    finally:
        client.drop_database(db_name)
        client.close()


def test_promote_keeps_the_targets_secret_in_each_element() -> None:
    from cfg.core.engine import promoted_doc

    coll = CollectionConfig(name="routes", id_field="id", secret_fields=("endpoints[].auth.api_key",),
                            promote_ignore=("endpoints[0].name",))
    source, target = _route("dev-a", "dev-b"), _route("prod-a", "prod-b")
    source["endpoints"][1]["model"] = "v2"
    target["endpoints"][0]["name"] = "prod-name"
    out = promoted_doc(source, target, coll)
    assert [ep["auth"]["api_key"] for ep in out["endpoints"]] == ["prod-a", "prod-b"]
    assert out["endpoints"][1]["model"] == "v2"                        # versioned content comes from the source
    assert out["endpoints"][0]["name"] == "prod-name"                  # an explicit index still works
    created = promoted_doc(source, None, coll)                         # a new record: no key from the source
    assert all("api_key" not in ep["auth"] for ep in created["endpoints"])
