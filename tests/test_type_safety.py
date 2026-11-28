# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Issue #51: datetimes must not silently become strings, and numeric "token" fields are not
secrets."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json

import pytest

from cfg.core.codec import decode_extended_json, encode_extended_json, type_losses
from cfg.core.config import SecretsConfig
from cfg.core.diff import diff_values, format_diff
from cfg.core.engine import RecordRef, SecretBlocked, TypeChangeBlocked
from cfg.interfaces import actions

from test_engine_safety import _engine

WHEN = datetime(2026, 11, 19, 8, 30, 0, 123000, tzinfo=timezone.utc)
REF = RecordRef("demo", "alpha")


def _seeded(**kwargs):
    live = {"id": "alpha", "value": 1, "meta": {"migrated_at": WHEN, "note": "x"}}
    engine, adapter = _engine(records={("demo", "alpha"): live}, **kwargs)
    engine.import_records(REF, message="seed")
    return engine, adapter


# --- codec ----------------------------------------------------------------------------------


def test_decode_handles_date_forms_at_every_depth() -> None:
    doc = {
        "a": {"$date": "2026-11-19T08:30:00.123Z"},
        "b": {"c": [{"$date": 1795077000123}, {"$date": {"$numberLong": "1795077000123"}}]},
        "n": {"$numberLong": "7"},
        "plain": "2026-11-19T08:30:00.123Z",
        "not_wrapper": {"$date": "2026-01-01T00:00:00Z", "extra": 1},
    }
    out = decode_extended_json(doc)
    assert out["a"] == WHEN
    assert out["b"]["c"] == [WHEN, WHEN]
    assert out["n"] == 7
    assert out["plain"] == "2026-11-19T08:30:00.123Z"  # ISO strings are never guessed
    assert out["not_wrapper"] == doc["not_wrapper"]


def test_decode_uses_hooks_for_driver_types_and_leaves_them_otherwise() -> None:
    raw = {"x": {"$numberDecimal": "1.50"}, "y": {"$oid": "0" * 24}}
    assert decode_extended_json(raw) == raw
    out = decode_extended_json(raw, {"$numberDecimal": Decimal, "$oid": lambda s: ("oid", s)})
    assert out == {"x": Decimal("1.50"), "y": ("oid", "0" * 24)}


def test_encode_round_trips_through_json() -> None:
    doc = {"meta": {"at": WHEN, "list": [WHEN]}, "price": Decimal("1.5")}
    wire = json.loads(json.dumps(encode_extended_json(doc)))
    assert wire["meta"]["at"] == {"$date": "2026-11-19T08:30:00.123000Z"}
    assert decode_extended_json(wire, {"$numberDecimal": Decimal}) == doc


def test_type_losses_flags_only_rich_types_that_lose_their_type() -> None:
    before = {"meta": {"at": WHEN, "n": 1, "s": "a"}, "list": [WHEN]}
    after = {"meta": {"at": WHEN.isoformat(), "n": 1.0, "s": 2}, "list": ["x"]}
    assert type_losses(before, after) == [
        {"path": "meta.at", "before_type": "datetime", "after_type": "str"},
        {"path": "list[0]", "before_type": "datetime", "after_type": "str"},
    ]


def test_diff_shows_type_only_changes() -> None:
    changes = diff_values({"at": WHEN}, {"at": "2026-11-19T08:30:00.123Z"})
    assert changes[0]["type_change"] == "datetime -> str"
    assert "change at (datetime -> str)" in format_diff(changes)
    # int vs float is not a type change worth flagging
    assert "type_change" not in diff_values({"n": 1}, {"n": 1.5})[0]


# --- commit paths ---------------------------------------------------------------------------


def test_commit_refuses_nested_datetime_turning_into_string() -> None:
    engine, adapter = _seeded()
    doc = {"id": "alpha", "value": 2, "meta": {"migrated_at": "2026-11-19T08:30:00.123Z", "note": "x"}}
    before = len(adapter.history)
    with pytest.raises(TypeChangeBlocked) as exc:
        engine.commit(REF, doc, message="bulk fix")
    assert exc.value.type_changes == [{"path": "meta.migrated_at", "before_type": "datetime", "after_type": "str"}]
    assert len(adapter.history) == before
    assert adapter.records[("demo", "alpha")]["meta"]["migrated_at"] == WHEN


def test_commit_decodes_extended_json_and_keeps_the_datetime() -> None:
    engine, adapter = _seeded()
    doc = {"id": "alpha", "value": 2, "meta": {"migrated_at": {"$date": "2026-11-19T08:30:00.123Z"}, "note": "x"}}
    result = engine.commit(REF, doc, message="bulk fix")
    assert result["state"] == "committed"
    assert adapter.records[("demo", "alpha")]["meta"]["migrated_at"] == WHEN
    assert engine.status(REF)[0].state == "clean"


def test_allow_type_change_is_audited() -> None:
    engine, adapter = _seeded()
    doc = {"id": "alpha", "value": 2, "meta": {"migrated_at": "2026-11-19", "note": "x"}}
    engine.commit(REF, doc, message="drop the date type on purpose", allow_type_change=True)
    meta = adapter.history[-1]["meta"]
    assert meta["allow_type_change"] is True
    assert meta["allow_type_change_reason"] == "drop the date type on purpose"
    assert meta["type_changes"][0]["path"] == "meta.migrated_at"


def test_dry_run_refuses_like_commit() -> None:
    engine, _ = _seeded()
    doc = {"id": "alpha", "value": 2, "meta": {"migrated_at": "2026-11-19T08:30:00.123Z", "note": "x"}}
    with pytest.raises(TypeChangeBlocked):
        engine.commit_preview(REF, doc)
    preview = engine.commit_preview(REF, doc, allow_type_change=True)
    assert preview["type_changes"][0]["path"] == "meta.migrated_at"


def test_bulk_commit_preflight_blocks_whole_batch() -> None:
    engine, adapter = _engine(records={
        ("demo", "alpha"): {"id": "alpha", "v": 1, "meta": {"at": WHEN}},
        ("demo", "beta"): {"id": "beta", "v": 1},
    })
    engine.import_records(None, message="seed")
    before = len(adapter.history)
    items = [
        (RecordRef("demo", "beta"), {"id": "beta", "v": 2}),
        (RecordRef("demo", "alpha"), {"id": "alpha", "v": 2, "meta": {"at": "2026-11-19T08:30:00.123Z"}}),
    ]
    with pytest.raises(TypeChangeBlocked):
        engine.commit_many(items, message="bulk")
    assert len(adapter.history) == before
    assert adapter.records[("demo", "beta")]["v"] == 1


def test_bulk_dry_run_lists_every_type_blocked_row() -> None:
    engine, _ = _engine(records={
        ("demo", "alpha"): {"id": "alpha", "v": 1, "meta": {"at": WHEN}},
        ("demo", "beta"): {"id": "beta", "v": 1, "meta": {"at": WHEN}},
    })
    engine.import_records(None, message="seed")
    items = [
        {"record": f"demo:{rid}", "doc": {"id": rid, "v": 2, "meta": {"at": "2026-11-19T08:30:00.123Z"}}}
        for rid in ("alpha", "beta")
    ]
    report, _ = actions.bulk_commit(engine, items, message="bulk", dry_run=True)
    assert report["summary"]["type_change_blocked"] == 2
    assert {r["state"] for r in report["results"]} == {"type_change_blocked"}


def test_export_then_import_preserves_datetimes() -> None:
    engine, adapter = _seeded()
    snap = json.loads(json.dumps(actions.to_json(engine.export_records())))
    assert snap["version"] == 2
    snap["items"][0]["doc"]["value"] = 5
    result, _ = actions.import_from_file(engine, snap, message="restore from export")
    assert result["state"] == "committed"
    assert adapter.records[("demo", "alpha")]["meta"]["migrated_at"] == WHEN


def test_set_keeps_nested_datetimes() -> None:
    engine, adapter = _seeded()
    result, _ = actions.set_fields(engine, "demo:alpha", [("value", 9)], message="bump")
    assert result["state"] == "committed"
    assert adapter.records[("demo", "alpha")]["meta"]["migrated_at"] == WHEN


def test_edit_tempfile_round_trips_datetimes(monkeypatch: pytest.MonkeyPatch) -> None:
    from cfg.cli import main as cli

    captured: dict[str, str] = {}

    def fake_editor(cmd, *a, **k):
        path = cmd[-1]
        with open(path, encoding="utf-8") as f:
            captured["text"] = f.read()
        data = json.loads(captured["text"])
        data["value"] = 3
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)

        class P:
            returncode = 0
        return P()

    monkeypatch.setattr("subprocess.run", fake_editor)
    monkeypatch.setenv("CFG_EDITOR", "true")
    engine, adapter = _seeded()
    edited = cli._edit_in_editor(adapter.records[("demo", "alpha")])
    assert '"$date"' in captured["text"]
    assert engine.commit(REF, edited, message="edit")["state"] == "committed"
    assert adapter.records[("demo", "alpha")]["meta"]["migrated_at"] == WHEN


# --- secret scan ----------------------------------------------------------------------------


def test_secret_name_check_skips_non_string_values() -> None:
    secrets = SecretsConfig(block_fields=("*token*",), block_values=())
    engine, adapter = _engine(records={("demo", "alpha"): {"id": "alpha"}}, secrets=secrets)
    engine.import_records(REF, message="seed")
    doc = {
        "id": "alpha",
        "pricing": {"reference_token_pricing": {"image_pixels_per_token": 4096, "per_token": 0.5}},
        "max_tokens": None,
        "token_enabled": True,
    }
    assert engine.commit(REF, doc, message="pricing")["state"] == "committed"
    with pytest.raises(SecretBlocked):
        engine.commit(REF, {**doc, "api_token": "abc123"}, message="real secret")
