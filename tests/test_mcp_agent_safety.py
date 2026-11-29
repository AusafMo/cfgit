# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Findings from a cold agent driving the MCP server: each test goes through FastMCP's real
argument validation (`mcp.call_tool`), the way a client does."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

import pytest

pytest.importorskip("mcp.server.fastmcp")

from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402

from cfg.core.engine import RecordRef  # noqa: E402
from cfg.interfaces import actions  # noqa: E402

from test_engine_safety import _engine  # noqa: E402

REF = RecordRef("demo", "flag")


@pytest.fixture()
def mcp_engine(monkeypatch: pytest.MonkeyPatch):
    from cfg.mcp import server

    engine, adapter = _engine(records={("demo", "flag"): {"id": "flag", "enabled": False, "owners": ["a"],
                                                          "starts_at": datetime(2026, 1, 1, tzinfo=timezone.utc)},
                                       ("demo", "other"): {"id": "other", "v": 1}})
    engine.import_records(None, message="seed")
    monkeypatch.setattr(actions, "make_engine", lambda ctx: engine)
    return server, engine, adapter


def call(server, name: str, args: dict[str, Any]) -> dict[str, Any]:
    _, structured = asyncio.run(server.mcp.call_tool(name, args))
    return structured


def test_unknown_arguments_are_rejected_not_dropped(mcp_engine) -> None:
    server, _, adapter = mcp_engine
    with pytest.raises(ToolError, match="Extra inputs are not permitted"):
        call(server, "cfg_set", {"record": "demo:flag", "assignments": {"enabled": True},
                                 "message": "m", "branch": "draft"})
    assert adapter.records[("demo", "flag")]["enabled"] is False
    with pytest.raises(ToolError, match="Extra inputs"):
        call(server, "cfg_pr_merge", {"id": "pr_x", "force": True})


def test_every_tool_advertises_a_closed_schema(mcp_engine) -> None:
    server, _, _ = mcp_engine
    tools = asyncio.run(server.mcp.list_tools())
    assert tools and all(t.inputSchema.get("additionalProperties") is False for t in tools)


def test_write_tools_require_a_message(mcp_engine) -> None:
    server, _, _ = mcp_engine
    with pytest.raises(ToolError):
        call(server, "cfg_set", {"record": "demo:flag", "assignments": {"enabled": True}})
    with pytest.raises(ToolError):
        call(server, "cfg_set", {"record": "demo:flag", "assignments": {"enabled": True}, "message": ""})


def test_import_dry_run_writes_nothing(mcp_engine) -> None:
    server, engine, adapter = mcp_engine
    adapter.records[("demo", "fresh")] = {"id": "fresh"}
    result = call(server, "cfg_import", {"record": "demo:fresh", "dry_run": True})
    assert result["data"][0]["state"] == "would_import"
    assert engine.adapter.get_head("demo", "fresh") is None


def test_partial_commit_is_refused_and_an_id_less_full_doc_stays_clean(mcp_engine) -> None:
    server, engine, adapter = mcp_engine
    shown = call(server, "cfg_show", {"record": "demo:flag", "ref": "=live"})["data"]
    result = call(server, "cfg_commit", {"record": "demo:flag", "doc_json": {"enabled": True},
                                         "message": "m", "expected_live_oid": shown["oid"]})
    assert result["state"] == "fields_removed" and result["status"] == "dirty"
    assert result["data"]["records"][0]["fields"] == ["owners", "starts_at"]
    assert adapter.records[("demo", "flag")]["owners"] == ["a"]

    doc = {k: v for k, v in shown["doc"].items() if k != "id"} | {"enabled": True}
    result = call(server, "cfg_commit", {"record": "demo:flag", "doc_json": doc, "message": "m",
                                         "expected_live_oid": shown["oid"]})
    assert result["state"] == "committed", result
    assert engine.status(REF)[0].state == "clean"  # used to read as drift: id missing from history


def test_commit_requires_expected_live_oid_and_accepts_an_object(mcp_engine) -> None:
    server, _, _ = mcp_engine
    with pytest.raises(ToolError, match="expected_live_oid"):
        call(server, "cfg_commit", {"record": "demo:other", "doc_json": {"v": 2}, "message": "m"})
    result = call(server, "cfg_commit", {"record": "demo:other", "doc_json": {"id": "other", "v": 2},
                                         "message": "m", "expected_live_oid": None})
    assert result["state"] == "committed"


def test_drift_can_be_discarded_and_the_discarded_doc_is_kept(mcp_engine) -> None:
    server, engine, adapter = mcp_engine
    adapter.records[("demo", "other")]["v"] = 99  # out-of-band edit
    refused = call(server, "cfg_restore", {"record": "demo:other", "ref": "=HEAD", "message": "m"})
    assert refused["state"] == "changed_outside_cfgit"
    assert "--discard-drift" in " ".join(refused["next"]["commands"])
    preview = call(server, "cfg_restore", {"record": "demo:other", "ref": "=HEAD", "message": "m",
                                           "dry_run": True, "discard_drift": True})
    assert preview["data"]["results"][0]["state"] == "would_restore"
    assert preview["data"]["changes"] == [{"path": "v", "op": "change", "before": 99, "after": 1}]
    done = call(server, "cfg_restore", {"record": "demo:other", "ref": "=HEAD", "message": "discard",
                                        "discard_drift": True})
    assert done["state"] == "restored" and adapter.records[("demo", "other")]["v"] == 1
    entry = engine.log(RecordRef("demo", "other"), limit=1)[0]
    assert entry["meta"]["discarded_drift"]["doc"]["v"] == 99
    assert engine.status(RecordRef("demo", "other"))[0].state == "clean"


def test_reusing_a_tag_name_is_refused_unless_forced(mcp_engine) -> None:
    server, _, _ = mcp_engine
    assert call(server, "cfg_tag", {"name": "before"})["status"] == "ok"
    again = call(server, "cfg_tag", {"name": "before"})
    assert again["status"] == "error" and "already exists" in again["message"]
    assert call(server, "cfg_tag", {"name": "before", "force": True})["status"] == "ok"


def test_rm_dry_run_state_reflects_the_block(mcp_engine) -> None:
    server, _, adapter = mcp_engine
    adapter.records[("demo", "other")]["uses"] = "flag"
    result = call(server, "cfg_rm", {"record": "demo:flag", "message": "m", "dry_run": True})
    assert result["state"] == "blocked_by_references"
    assert result["data"]["impact"]["affected_records"][0]["record_id"] == "other"
    assert result["data"]["impact"]["code_references"] == []


def test_list_value_in_a_list_edit_applies_per_element(mcp_engine) -> None:
    server, _, adapter = mcp_engine
    call(server, "cfg_set", {"record": "demo:flag", "assignments": {"owners+=": ["b", "a", "c"]}, "message": "m"})
    assert adapter.records[("demo", "flag")]["owners"] == ["a", "b", "c"]
    call(server, "cfg_set", {"record": "demo:flag", "assignments": {"owners-=": ["a", "c"]}, "message": "m"})
    assert adapter.records[("demo", "flag")]["owners"] == ["b"]


def test_refusals_carry_a_machine_readable_state(mcp_engine) -> None:
    server, _, _ = mcp_engine
    result = call(server, "cfg_set", {"record": "demo:flag", "assignments": {"starts_at": "2026-02-01T00:00:00Z"},
                                      "message": "m"})
    assert result["status"] == "error" and result["state"] == "type_change_blocked"


def test_dry_runs_show_what_references_the_record(mcp_engine) -> None:
    server, _, adapter = mcp_engine
    adapter.records[("demo", "other")]["uses"] = "flag"
    result = call(server, "cfg_set", {"record": "demo:flag", "assignments": {"enabled": True},
                                      "message": "m", "dry_run": True})
    assert result["data"]["impact"]["affected_records"][0]["record_id"] == "other"


def test_server_ships_instructions() -> None:
    from cfg.mcp import server

    text = server.mcp._mcp_server.create_initialization_options().instructions
    assert "expected_live_oid" in text and "Extended JSON" in text and "discard_drift" in text


# --- second cold-agent run ------------------------------------------------------------------


def test_remedy_commands_and_actions_name_the_env_they_apply_to() -> None:
    from cfg.core import remedy

    nxt = remedy.next_for(state="changed_outside_cfgit", record="flags:x", env="prod").to_json()
    assert all(cmd.startswith("cfg --env prod ") for cmd in nxt["commands"])
    restore = next(a for a in nxt["actions"] if a["tool"] == "cfg_restore")
    assert restore["args"] == {"env": "prod", "record": "flags:x", "ref": "=HEAD", "discard_drift": True,
                               "message": "discard drift"}
    assert restore["writes"] is True  # suggestions that write say so
    assert "writes" not in next(a for a in nxt["actions"] if a["tool"] == "cfg_diff")
    src = remedy.next_for(state="source_drifted", record="flags:x", env="prod", from_env="dev").to_json()
    assert src["commands"][0] == "cfg --env dev diff flags:x '=HEAD' '=live'"  # zsh-safe


def test_server_refuses_a_config_other_than_the_one_it_started_with(monkeypatch, tmp_path) -> None:
    from cfg.mcp import server

    pinned = tmp_path / ".cfg.toml"
    monkeypatch.setattr(server, "_PINNED_CONFIG", pinned)
    monkeypatch.delenv("CFGIT_MCP_ALLOW_CONFIG_OVERRIDE", raising=False)
    assert server._pinned(None) is None and server._pinned(str(pinned)) == str(pinned)
    with pytest.raises(ValueError, match="pinned"):
        server._pinned("/somewhere/else/.cfg.toml")
    monkeypatch.setenv("CFGIT_MCP_ALLOW_CONFIG_OVERRIDE", "1")
    assert server._pinned("/somewhere/else/.cfg.toml") == "/somewhere/else/.cfg.toml"


def test_a_date_string_on_a_new_field_is_written_but_warned(mcp_engine) -> None:
    server, _, adapter = mcp_engine
    result = call(server, "cfg_set", {"record": "demo:flag", "assignments": {"ends_at": "2027-01-01T00:00:00Z"},
                                      "message": "m"})
    assert result["state"] == "committed"
    assert result["data"]["warnings"][0]["path"] == "ends_at"


def test_cli_style_assignment_string_is_accepted(mcp_engine) -> None:
    server, _, adapter = mcp_engine
    call(server, "cfg_set", {"record": "demo:other", "assignments": "v=5 note=str:hi", "message": "m"})
    assert adapter.records[("demo", "other")]["v"] == 5 and adapter.records[("demo", "other")]["note"] == "hi"


def test_adopt_dry_run_shows_the_drift_and_writes_nothing(mcp_engine) -> None:
    server, engine, adapter = mcp_engine
    adapter.records[("demo", "other")]["v"] = 7
    result = call(server, "cfg_adopt", {"record": "demo:other", "dry_run": True})
    assert result["data"][0]["state"] == "would_adopt"
    assert result["data"][0]["changes"] == [{"path": "v", "op": "change", "before": 1, "after": 7}]
    assert engine.status(RecordRef("demo", "other"))[0].state == "changed_outside_cfgit"


def test_impact_of_a_proposed_document_before_writing_it(mcp_engine) -> None:
    server, _, adapter = mcp_engine
    adapter.records[("demo", "other")]["uses"] = "flag"
    shown = call(server, "cfg_show", {"record": "demo:flag", "ref": "=live"})["data"]["doc"]
    result = call(server, "cfg_impact", {"record": "demo:flag", "doc_json": shown | {"enabled": True}})
    assert result["data"]["to"] == "(proposed)" and result["data"]["changed_paths"] == ["enabled"]
    assert result["data"]["affected_records"][0]["record_id"] == "other"
    assert adapter.records[("demo", "flag")]["enabled"] is False


def test_bad_inputs_get_plain_messages(mcp_engine) -> None:
    server, _, _ = mcp_engine
    bad_json = call(server, "cfg_commit", {"record": "demo:other", "doc_json": "{oops", "message": "m",
                                           "expected_live_oid": None})
    assert "doc_json is not valid JSON" in bad_json["message"]
    since = call(server, "cfg_log", {"record": "demo:other", "since": "yesterday"})
    assert "7d / 12h" in since["message"]
    assert call(server, "cfg_log", {"record": "demo:other", "since": "30m"})["status"] == "ok"


def test_naive_and_aware_datetimes_for_the_same_instant_are_not_a_change() -> None:
    from cfg.core.diff import diff_values

    assert diff_values({"at": datetime(2026, 1, 1)}, {"at": datetime(2026, 1, 1, tzinfo=timezone.utc)}) == []


# --- third cold-agent run -------------------------------------------------------------------


def test_assignment_strings_keep_json_values_and_spaces(mcp_engine) -> None:
    server, _, adapter = mcp_engine
    call(server, "cfg_set", {"record": "demo:flag", "assignments": 'owners+=["b","c"] note=two words here',
                             "message": "m"})
    assert adapter.records[("demo", "flag")]["owners"] == ["a", "b", "c"]
    assert adapter.records[("demo", "flag")]["note"] == "two words here"
    call(server, "cfg_set", {"record": "demo:flag", "assignments": ["note=x", "enabled=true"], "message": "m"})
    assert adapter.records[("demo", "flag")]["enabled"] is True


def test_date_only_strings_are_warned_too(mcp_engine) -> None:
    server, _, _ = mcp_engine
    result = call(server, "cfg_set", {"record": "demo:flag", "assignments": {"review_at": "2027-01-05"},
                                      "message": "m"})
    assert result["data"]["warnings"][0]["path"] == "review_at"


def test_writes_to_a_needs_approval_env_carry_a_warning(mcp_engine) -> None:
    server, engine, _ = mcp_engine
    env = engine.config.envs["dev"]
    object.__setattr__(env, "needs_approval", True)
    result = call(server, "cfg_set", {"record": "demo:flag", "assignments": {"enabled": True}, "message": "m"})
    assert result["state"] == "committed" and "needs_approval" in result["warnings"][0]
    preview = call(server, "cfg_set", {"record": "demo:flag", "assignments": {"enabled": False}, "message": "m",
                                       "dry_run": True})
    assert "warnings" not in preview


def test_cfg_tag_without_a_name_lists_tags_and_writes_nothing(mcp_engine) -> None:
    server, _, adapter = mcp_engine
    assert call(server, "cfg_tag", {})["data"] == []
    call(server, "cfg_tag", {"name": "release-1"})
    history_before = [dict(row) for row in adapter.history]
    listed = call(server, "cfg_tag", {})
    assert listed["status"] == "ok" and listed["data"] == [{"tag": "release-1", "count": 2}]
    assert "warnings" not in listed
    assert adapter.history == history_before


READ_ONLY_TOOLS = {
    "cfg_whoami", "cfg_status", "cfg_doctor", "cfg_export", "cfg_diff", "cfg_impact", "cfg_log",
    "cfg_recent_history", "cfg_show", "cfg_branch_list", "cfg_branch_diff", "cfg_branch_log",
    "cfg_pr_list", "cfg_pr_show", "cfg_fsck", "cfg_identity_hash",
}
DESTRUCTIVE_TOOLS = {
    "cfg_import", "cfg_commit", "cfg_bulk_commit", "cfg_set", "cfg_promote", "cfg_rm", "cfg_restore",
    "cfg_branch_delete", "cfg_pr_merge",
}


def test_every_tool_has_a_title_and_honest_behaviour_hints() -> None:
    from cfg.mcp import server

    tools = asyncio.run(server.mcp.list_tools())
    assert len(tools) == 33
    for tool in tools:
        hints = tool.annotations
        assert tool.title and hints is not None and hints.title == tool.title, tool.name
        assert hints.readOnlyHint is (tool.name in READ_ONLY_TOOLS), tool.name
        assert hints.destructiveHint is (tool.name in DESTRUCTIVE_TOOLS), tool.name
        # only narration (an AI provider) and the update check (PyPI) leave the databases
        assert hints.openWorldHint is (tool.name in {"cfg_impact", "cfg_check_update"}), tool.name


def test_every_tool_and_parameter_is_described() -> None:
    from cfg.mcp import server

    for tool in asyncio.run(server.mcp.list_tools()):
        assert len(tool.description or "") >= 150, tool.name
        for name, schema in tool.inputSchema["properties"].items():
            assert schema.get("description"), f"{tool.name}.{name}"
