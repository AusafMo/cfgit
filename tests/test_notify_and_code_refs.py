# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Issue #50: commit notifications and code references in impact."""
from __future__ import annotations

from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
import threading

import pytest

from cfg.core.config import CollectionConfig, NotifyConfig, _load_collection, _load_notify
from cfg.core.engine import RecordRef
from cfg.interfaces import actions
from cfg.notify import make_notifier, slack_text

from test_engine_safety import _engine

ROOT = Path(__file__).resolve().parent.parent
REF = RecordRef("demo", "flag")


def _notifying(notify: NotifyConfig, coll: CollectionConfig | None = None, records=None):
    engine, adapter = _engine(collection=coll, records=records or {("demo", "flag"): {"id": "flag", "mode": "on"}})
    env = engine.config.envs["dev"]
    engine.config = replace(engine.config, envs={"dev": replace(env, notify=notify)})
    sent: list[dict] = []
    engine.notifier = sent.append
    engine.import_records(None, message="seed")
    return engine, adapter, sent


def test_config_parses_notify_and_code_refs() -> None:
    n = _load_notify({"webhook": "env:HOOK", "collections": ["flags"]}, env_name="prod")
    assert n.webhook == "env:HOOK" and n.collections == ("flags",) and n.include_values is False
    with pytest.raises(ValueError):
        _load_notify({"collections": ["x"]}, env_name="prod")
    c = _load_collection({"name": "f", "id_field": "id", "code_refs": {"roots": ["app"]}})
    assert "{id}" in c.code_refs["pattern"]
    with pytest.raises(ValueError):
        _load_collection({"name": "f", "id_field": "id", "code_refs": {"roots": ["app"], "pattern": "x"}})


def test_every_write_emits_one_event_with_paths_only() -> None:
    engine, _, sent = _notifying(NotifyConfig(webhook="http://x"))
    engine.commit(REF, {"id": "flag", "mode": "off"}, message="off")
    actions.set_fields(engine, "demo:flag", [("mode", "on")], message="on")
    engine.add(RecordRef("demo", "new"), {"mode": "on"}, message="add")
    engine.rm(RecordRef("demo", "new"), message="rm")
    engine.restore(REF, "@1", message="restore")
    assert [e["op"] for e in sent] == ["commit", "commit", "add", "delete", "restore"]
    first = sent[0]
    assert first["env"] == "dev" and first["author"] == "dev@example.com" and first["message"] == "off"
    assert first["records"] == [{"record": "demo:flag", "collection": "demo", "record_id": "flag",
                                 "seq": 2, "oid": first["records"][0]["oid"], "changed_paths": ["mode"]}]
    assert "changes" not in first["records"][0]  # values never leave unless include_values


def test_bulk_commit_is_one_event_and_values_are_opt_in() -> None:
    engine, _, sent = _notifying(
        NotifyConfig(webhook="http://x", include_values=True),
        records={("demo", "a"): {"id": "a", "v": 1}, ("demo", "b"): {"id": "b", "v": 1}},
    )
    engine.commit_many([(RecordRef("demo", "a"), {"id": "a", "v": 2}), (RecordRef("demo", "b"), {"id": "b", "v": 3})],
                       message="bulk")
    assert len(sent) == 1 and sent[0]["count"] == 2
    assert sent[0]["records"][1]["changes"] == [{"path": "v", "op": "change", "before": 1, "after": 3}]


def test_collection_filter_and_noop_send_nothing() -> None:
    engine, _, sent = _notifying(NotifyConfig(webhook="http://x", collections=("other",)))
    engine.commit(REF, {"id": "flag", "mode": "off"}, message="m")
    assert sent == []
    engine2, _, sent2 = _notifying(NotifyConfig(webhook="http://x"))
    engine2.commit(REF, {"id": "flag", "mode": "on"}, message="noop")
    assert sent2 == []


def test_failing_notifier_never_fails_the_write() -> None:
    engine, adapter, _ = _notifying(NotifyConfig(webhook="http://x"))

    def boom(event):
        raise RuntimeError("hook down")

    engine.notifier = boom
    assert engine.commit(REF, {"id": "flag", "mode": "off"}, message="m")["state"] == "committed"
    assert adapter.records[("demo", "flag")]["mode"] == "off"


def test_webhook_and_slack_posts_over_http(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/hook"
    monkeypatch.setenv("CFGIT_TEST_SLACK", url)
    try:
        notifier = make_notifier(NotifyConfig(webhook=url, slack_webhook="env:CFGIT_TEST_SLACK"))
        engine, _, _ = _notifying(NotifyConfig(webhook=url))
        engine.notifier = notifier
        engine.commit(REF, {"id": "flag", "mode": "off"}, message="turn off")
        assert received[0]["records"][0]["changed_paths"] == ["mode"]
        assert "demo:flag" in received[1]["text"] and "mode" in received[1]["text"]
        # unreachable hook: logged, write still fine
        engine.notifier = make_notifier(NotifyConfig(webhook="http://127.0.0.1:9/nope"))
        assert engine.commit(REF, {"id": "flag", "mode": "on"}, message="m")["state"] == "committed"
        assert "notify webhook failed" in capsys.readouterr().err
    finally:
        server.shutdown()


def test_slack_text_caps_records() -> None:
    event = {"env": "prod", "author": "a", "op": "commit", "count": 12, "message": "m",
             "records": [{"record": f"c:{i}", "seq": 1, "changed_paths": ["x"]} for i in range(12)]}
    text = slack_text(event)
    assert text.count("•") == 10 and "and 2 more" in text


def _plugin():
    import importlib

    sys.path.insert(0, str(ROOT / "plugins" / "cfg_impact"))
    return importlib.import_module("cfg_impact.overview")


def test_code_refs_in_impact_and_rm(tmp_path: Path) -> None:
    app = tmp_path / "app"
    app.mkdir()
    (app / "router.py").write_text('if feature_flags.is_on("new_router"):\n    pass\nprint("new_router_v2")\n')
    (app / "skip.bin").write_bytes(b"\xff\xfe new_router")
    coll = CollectionConfig(
        name="demo", id_field="id",
        code_refs={"roots": ["app"], "pattern": r'feature_flags\.is_on\(\s*["\']{id}["\']', "globs": ["*.py"]},
    )
    engine, adapter = _engine(collection=coll, records={("demo", "new_router"): {"id": "new_router"},
                                                        ("demo", "unused"): {"id": "unused"}})
    engine.config = replace(engine.config, path=tmp_path / ".cfg.toml")
    engine.import_records(None, message="seed")
    overview = _plugin()
    code = overview.code_references(engine, "demo:new_router")
    assert code["checked"] and [(Path(m["file"]).name, m["line"]) for m in code["matches"]] == [("router.py", 1)]
    assert overview.code_references(engine, "demo:unused")["matches"] == []
    report = overview.deterministic_overview(engine, "demo:new_router")
    assert report["code_references"]["matches"] and "Code reads it in 1 place" in report["summary"]
    assert "No code reference found" in overview.deterministic_overview(engine, "demo:unused")["summary"]
    result, _ = actions.rm(engine, "demo:new_router", message="x")
    assert result["state"] == "blocked_by_references"
    assert actions.rm(engine, "demo:unused", message="x")[0]["state"] == "deleted"
