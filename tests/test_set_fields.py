# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""cfg set: dotted-path scalar edits that route through the drift-guarded commit path."""
from __future__ import annotations

import pytest

from cfg.core.config import SecretsConfig
from cfg.core.engine import ListOp, RecordRef, SecretBlocked, _set_dotted
from cfg.interfaces import actions

from test_engine_safety import _engine


# --- _set_dotted unit tests -----------------------------------------------------------------


def test_set_dotted_nested_creates_intermediate():
    doc = {"id": "a"}
    _set_dotted(doc, "retry.max", 3)
    assert doc == {"id": "a", "retry": {"max": 3}}


def test_set_dotted_list_index():
    doc = {"tags": ["x", "y", "z"]}
    _set_dotted(doc, "tags[1]", "Y")
    assert doc["tags"] == ["x", "Y", "z"]


def test_set_dotted_list_index_out_of_range_raises():
    doc = {"tags": ["x"]}
    with pytest.raises(ValueError, match="out of range"):
        _set_dotted(doc, "tags[5]", "boom")


def test_set_dotted_on_non_object_raises():
    doc = {"n": 1}
    with pytest.raises(ValueError):
        _set_dotted(doc, "n.deep", 2)


# --- value coercion -------------------------------------------------------------------------


def test_parse_assignments_json_coercion_and_str_escape():
    got = dict(actions.parse_assignments(["enabled=true", "n=5", "tags=[\"a\",\"b\"]", "ver=str:1.0"]))
    assert got["enabled"] is True
    assert got["n"] == 5
    assert got["tags"] == ["a", "b"]
    assert got["ver"] == "1.0"  # str: forced string, not float


def test_parse_assignments_bare_string_falls_back():
    got = dict(actions.parse_assignments(["model=gpt-4o"]))
    assert got["model"] == "gpt-4o"


# --- routes through commit (the safety property) --------------------------------------------


def test_set_writes_via_commit_and_updates_history():
    engine, adapter = _engine(records={("demo", "alpha"): {"id": "alpha", "value": 1}})
    engine.commit(RecordRef("demo", "alpha"), {"id": "alpha", "value": 1}, message="seed")
    before = len(adapter.history)

    result, code = actions.set_fields(
        engine, "demo:alpha", [("value", 2)], message="bump value"
    )
    assert result["state"] == "committed"
    assert len(adapter.history) == before + 1


def test_set_refuses_on_drift_like_a_real_commit():
    engine, adapter = _engine(records={("demo", "alpha"): {"id": "alpha", "value": 1}})
    engine.commit(RecordRef("demo", "alpha"), {"id": "alpha", "value": 1}, message="seed")
    adapter.records[("demo", "alpha")] = {"id": "alpha", "value": 99}  # out-of-band write
    before = len(adapter.history)

    result, code = actions.set_fields(engine, "demo:alpha", [("value", 2)], message="bump")
    assert result["state"] == "changed_outside_cfgit"
    assert code == actions.EXIT_DIRTY
    assert len(adapter.history) == before  # nothing written — inherited clobber guard


def test_set_dry_run_previews_without_writing():
    engine, adapter = _engine(records={("demo", "alpha"): {"id": "alpha", "value": 1}})
    engine.commit(RecordRef("demo", "alpha"), {"id": "alpha", "value": 1}, message="seed")
    before = len(adapter.history)

    result, code = actions.set_fields(engine, "demo:alpha", [("value", 2)], message="(dry-run)", dry_run=True)
    assert result["state"] == "would_commit"
    assert len(adapter.history) == before


def test_set_secret_policy_still_applies():
    engine, adapter = _engine(
        records={("demo", "alpha"): {"id": "alpha", "value": 1}},
        secrets=SecretsConfig(block_fields=("*api_key*",), block_values=("sk-[A-Za-z0-9]{6,}",)),
    )
    engine.commit(RecordRef("demo", "alpha"), {"id": "alpha", "value": 1}, message="seed")

    with pytest.raises(SecretBlocked):
        actions.set_fields(engine, "demo:alpha", [("api_key", "sk-ABCDEF1234")], message="leak")


def test_assignments_from_payload_accepts_dict_and_list():
    from_dict = actions._assignments_from_payload({"a": 1, "b.c": True})
    assert ("a", 1) in from_dict and ("b.c", True) in from_dict
    from_list = actions._assignments_from_payload(["x=1"])
    assert from_list == [("x", 1)]


# --- list operators (#49) -------------------------------------------------------------------


def _orgs_engine(orgs=None):
    doc = {"id": "flag", "mode": "on"}
    if orgs is not None:
        doc["orgs"] = orgs
    engine, adapter = _engine(records={("demo", "flag"): doc})
    engine.import_records(RecordRef("demo", "flag"), message="seed")
    return engine, adapter


def test_parse_list_operators():
    got = actions.parse_assignments(["orgs+=abc", "orgs-=str:5", "n=1"])
    assert got[0] == ("orgs", ListOp("append", "abc"))
    assert got[1] == ("orgs", ListOp("remove", "5"))
    assert got[2] == ("n", 1)


def test_append_if_absent_and_several_in_one_commit():
    engine, adapter = _orgs_engine(["a"])
    result, _ = actions.set_fields(
        engine, "demo:flag", actions.parse_assignments(["orgs+=b", "orgs+=a", "orgs+=c"]), message="add"
    )
    assert result["state"] == "committed"
    assert adapter.records[("demo", "flag")]["orgs"] == ["a", "b", "c"]
    assert adapter.history[-1]["seq"] == 2  # one commit, not three


def test_append_creates_missing_array():
    engine, adapter = _orgs_engine()
    actions.set_fields(engine, "demo:flag", actions.parse_assignments(["rules.orgs+=x"]), message="add")
    assert adapter.records[("demo", "flag")]["rules"] == {"orgs": ["x"]}


def test_remove_all_occurrences_compares_coerced_values():
    engine, adapter = _orgs_engine(["a", 5, "5", "a"])
    actions.set_fields(engine, "demo:flag", actions.parse_assignments(["orgs-=a", "orgs-=5"]), message="rm")
    assert adapter.records[("demo", "flag")]["orgs"] == ["5"]


def test_remove_missing_value_is_noop():
    engine, _ = _orgs_engine(["a"])
    result, _ = actions.set_fields(engine, "demo:flag", actions.parse_assignments(["orgs-=zzz"]), message="rm")
    assert result["state"] == "noop"


def test_list_op_on_non_array_errors():
    engine, _ = _orgs_engine()
    with pytest.raises(ValueError, match="needs an array"):
        actions.set_fields(engine, "demo:flag", actions.parse_assignments(["mode+=x"]), message="bad")


def test_list_op_dry_run_shows_resulting_list():
    engine, adapter = _orgs_engine(["a"])
    result, _ = actions.set_fields(
        engine, "demo:flag", actions.parse_assignments(["orgs+=b"]), message="x", dry_run=True
    )
    assert result["state"] == "would_commit"
    assert result["changes"] == [{"path": "orgs", "op": "change", "before": ["a"], "after": ["a", "b"]}]
    assert adapter.records[("demo", "flag")]["orgs"] == ["a"]


def test_list_ops_from_mcp_payload_shapes():
    engine, adapter = _orgs_engine(["a"])
    actions.run_named_action("set", engine, {"record": "demo:flag", "assignments": {"orgs+=": "b", "orgs-=": "a"}, "message": "m"})
    assert adapter.records[("demo", "flag")]["orgs"] == ["b"]
    actions.run_named_action("set", engine, {
        "record": "demo:flag",
        "assignments": [{"field": "orgs", "op": "append", "value": "c"}],
        "message": "m",
    })
    assert adapter.records[("demo", "flag")]["orgs"] == ["b", "c"]


def test_dict_keys_ending_in_dash_are_plain_fields():
    assert actions._assignments_from_payload({"a-": 1}) == [("a-", 1)]


def test_set_refuses_when_live_moved_after_doc_was_built():
    from cfg.adapters.base import StaleLive

    engine, adapter = _orgs_engine(["a"])
    doc, base = engine.build_commit_doc_with_base(RecordRef("demo", "flag"), actions.parse_assignments(["orgs+=b"]))
    # a concurrent cfgit commit lands between building and committing
    engine.commit(RecordRef("demo", "flag"), {"id": "flag", "mode": "on", "orgs": ["a", "z"]}, message="other")
    with pytest.raises(StaleLive):
        engine.commit(RecordRef("demo", "flag"), doc, message="mine", base_live_oid=base)
    assert adapter.records[("demo", "flag")]["orgs"] == ["a", "z"]
