# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Issue #70: previews for the branch and PR writes (branch commit, PR merge, branch delete)."""
from __future__ import annotations

from cfg.core.config import BranchesConfig
from cfg.core.engine import RecordRef
from cfg.interfaces import actions

from test_engine_safety import _engine

REF = RecordRef("demo", "alpha")


def _branched():
    engine, adapter = _engine(records={("demo", "alpha"): {"id": "alpha", "value": 1}},
                              branches=BranchesConfig(enabled=True))
    engine.import_records(None, message="seed")
    engine.branch_create("draft")
    return engine, adapter


def _call(engine, name, payload):
    return actions.envelope(actions.run_named_action, name, engine, payload)


def test_branch_commit_dry_run_shows_the_change_and_writes_no_ref() -> None:
    engine, _ = _branched()
    result = _call(engine, "commit", {"record": "demo:alpha", "doc": {"id": "alpha", "value": 2},
                                      "branch": "draft", "dry_run": True})
    assert result["state"] == "would_commit" and result["data"]["against"] == "main"
    assert result["data"]["changes"] == [{"path": "value", "op": "change", "before": 1, "after": 2}]
    assert engine.branch_log("draft") == []
    engine.branch_commit("draft", REF, {"id": "alpha", "value": 2}, message="d1")
    again = _call(engine, "commit", {"record": "demo:alpha", "doc": {"id": "alpha", "value": 3},
                                     "branch": "draft", "dry_run": True})
    assert again["data"]["against"] == "branch draft"
    assert again["data"]["changes"] == [{"path": "value", "op": "change", "before": 2, "after": 3}]
    bulk = _call(engine, "bulk_commit", {"items": [{"record": "demo:alpha", "doc": {"id": "alpha", "value": 4}}],
                                         "branch": "draft", "dry_run": True})
    assert bulk["state"] == "dry_run" and bulk["data"]["results"][0]["state"] == "would_commit"
    assert len(engine.branch_log("draft")) == 1


def test_pr_merge_dry_run_checks_everything_and_merges_nothing() -> None:
    engine, adapter = _branched()
    engine.branch_commit("draft", REF, {"id": "alpha", "value": 2}, message="d1")
    pr = engine.pr_create(base="main", head="draft", message="review")
    preview = _call(engine, "pr_merge", {"id": pr["id"], "dry_run": True})
    assert preview["status"] == "ok" and preview["state"] == "would_merge"
    assert preview["data"]["results"][0]["changes"] == [{"path": "value", "op": "change", "before": 1, "after": 2}]
    assert adapter.records[("demo", "alpha")]["value"] == 1 and engine.pr_show(pr["id"])["status"] == "open"
    adapter.records[("demo", "alpha")]["value"] = 9  # drift: the preview refuses like the merge would
    blocked = _call(engine, "pr_merge", {"id": pr["id"], "dry_run": True})
    assert blocked["status"] == "dirty" and blocked["state"] == "changed_outside_cfgit"


def test_branch_delete_dry_run_lists_what_would_go() -> None:
    engine, _ = _branched()
    engine.branch_commit("draft", REF, {"id": "alpha", "value": 2}, message="d1")
    result = _call(engine, "branch_delete", {"name": "draft", "dry_run": True})
    assert result["state"] == "would_delete"
    assert result["data"]["commits"] == 1 and result["data"]["records"] == ["demo:alpha"]
    assert "draft" in [b["name"] for b in engine.branch_list()]
