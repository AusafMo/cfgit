# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""MCP server for cfgit."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from cfg.core.identity import MIN_TOKEN_LENGTH, hash_token
from cfg.interfaces import actions
from cfg.interfaces.actions import ActionContext

try:  # pragma: no cover - exercised when cfgit[mcp] is installed
    from mcp.server.fastmcp import FastMCP
except ModuleNotFoundError:  # pragma: no cover
    FastMCP = None  # type: ignore[assignment]


def _mcp_missing_message() -> str:
    """Actionable install hint. `cfg-mcp` is commonly launched by an MCP client (e.g. via a
    one-click deeplink) against a cfgit that was installed WITHOUT the mcp extra. For a pipx
    install, `pip install cfgit[mcp]` is the wrong fix (it won't touch the pipx venv), so lead
    with `pipx inject` when we detect we're running from one."""
    import sys

    base = (
        "The cfgit MCP server needs the 'mcp' package, which is not installed in this "
        "environment. cfgit was installed without the [mcp] extra."
    )
    if "/pipx/venvs/" in sys.prefix or "/pipx/venvs/" in sys.executable:
        return (
            f"{base}\nFix (pipx): pipx inject cfgit 'mcp>=1.0,<2'\n"
            "or reinstall with the extra: pipx install 'cfgit[mcp]' --force"
        )
    return f"{base}\nFix: pip install 'cfgit[mcp]'  (mcp 2.0 is not yet supported; the extra pins mcp<2)"


INSTRUCTIONS = """\
cfgit versions live database records (Mongo documents / Postgres rows) like git: every write
goes through a drift-guarded, transactional path and becomes a history version you can diff,
promote and restore. The database stays the source of truth; nothing here edits it raw.

Addressing: records are "collection:id". Refs: =live (what the database holds now), =HEAD
(last recorded version), @<seq>, tag:<name>, or an oid prefix. `env` picks the database from
.cfg.toml and defaults to "dev": pass env explicitly for anything else, and confirm with the
user before writing to a production env.

Every tool returns {status, code, message, data, state, next}. `status` ("ok" | "dirty" |
"error" | "commit_unknown" | ...) and `state` are authoritative: a refusal is a normal result
(status "dirty"/"error"), not an MCP error. MCP-level errors only mean bad arguments (unknown
or missing arguments are rejected). `next` explains a refusal: `next.actions` are ready tool
calls ({tool, args}); `next.commands` are the same in CLI spelling. An action marked
"writes": true changes data: preview it with dry_run and confirm with the user before running
it. Writes to an env marked needs_approval carry a `warnings` entry: get the user's go first.
A plain string that looks like a date on a new field is stored as text and comes back with a
`warnings` entry; send {"$date": ...} for a date. This server is pinned to the .cfg.toml it
started with; leave config_file unset.

Workflow:
1. cfg_status (drift: changed_outside_cfgit = someone wrote outside cfgit), cfg_diff to look.
2. Partial edits: cfg_set (dotted paths, `field+=`/`field-=` for arrays). It recomputes from
   live atomically, so no read is needed.
3. Whole-document edits: cfg_show(ref="=live") -> edit that doc -> cfg_commit(doc_json,
   expected_live_oid=<oid from show>). Commit REPLACES the record; a doc missing fields is
   refused (fields_removed) unless allow_remove_fields=true.
4. Values keep their stored type only as Extended JSON: {"$date": "...Z"}, {"$numberDecimal":
   "1.50"}, {"$oid": "..."}. cfg_show and cfg_export emit it; a plain ISO string over a stored
   date is refused (type_change_blocked) rather than silently changing the type.
5. Preview before writing: dry_run=true on cfg_commit / cfg_set / cfg_import / cfg_promote /
   cfg_rm / cfg_restore / cfg_adopt / cfg_pr_merge / cfg_branch_delete writes nothing and shows the delta plus the records and
   code (file:line) that reference the record. cfg_impact(record, doc_json=<proposed doc>)
   gives the full impact report (risk, references, optional LLM narration) before a write;
   without doc_json it compares two stored refs (by default the drift, =HEAD to =live).
6. Drift: accept it with cfg_adopt, or discard it with cfg_restore(record, ref="=HEAD",
   discard_drift=true) (the discarded doc is kept in history).
7. Releases: cfg_tag a rollback point, cfg_promote(from_env, to_env, record or tag) to copy
   recorded versions between envs, cfg_restore(tag=...) to roll back.
8. A stale_base result means another write landed first: re-read and redo your edit (cfg_set:
   just rerun). commit_unknown means the database lost the commit acknowledgement: check
   cfg_log for the seq in data.records before retrying.
Always pass a real `message`: it is the history entry's reason.
"""


def _mcp() -> Any:
    if FastMCP is None:
        raise ModuleNotFoundError(_mcp_missing_message())
    return FastMCP("cfgit", instructions=INSTRUCTIONS)


mcp = _mcp()


@mcp.tool()
def cfg_whoami(
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Report the resolved identity, env, database, permission role, and identity mode."""
    return _call("whoami", {}, config_file=config_file, env=env, author=author)


@mcp.tool()
def cfg_init(
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Initialize cfgit history/heads (and branch refs if enabled) for the configured env."""
    return _call("init", {}, config_file=config_file, env=env, author=author)


@mcp.tool()
def cfg_status(
    record: Annotated[str | None, Field(description="Optional collection:id to scope to one record; omit for all tracked records.")] = None,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Report drift: which live records changed outside cfgit vs their recorded head."""
    return _call("status", {"record": record}, config_file=config_file, env=env, author=author)


@mcp.tool()
def cfg_doctor(
    record: Annotated[str | None, Field(description="Optional collection:id to scope to one record; omit for all tracked records.")] = None,
    large_field_bytes: Annotated[int, Field(description="Byte threshold above which a field is flagged as oversized.")] = 20000,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Read-only preflight before import/commit: reports secret-deny matches,
    oversized fields, and key issues per collection, with paste-ready secret_fields
    / ignore_fields snippets. Writes nothing."""
    return _call(
        "doctor",
        {"record": record, "large_field_bytes": large_field_bytes},
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool()
def cfg_import(
    record: Annotated[str | None, Field(description="Record address as collection:id, e.g. agent_configs:refund_resolution.")] = None,
    all_records: Annotated[bool, Field(description="Import every configured collection instead of a single record.")] = False,
    from_export: Annotated[dict[str, Any] | list[dict[str, Any]] | None, Field(description="A cfg_export artifact (dict or list) to restore documents from, via the drift-guarded bulk path.")] = None,
    dry_run: Annotated[bool, Field(description="Preview the change and return the would-be result without writing anything.")] = False,
    no_validate: Annotated[bool, Field(description="Skip the collection validator for an emergency write (recorded in history). Off by default.")] = False,
    message: Annotated[str, Field(description="Human-readable commit/operation message.")] = "initial import",
    allow_secret: Annotated[bool, Field(description="Allow committing values that match secret-deny rules (logged). Off by default.")] = False,
    allow_type_change: Annotated[bool, Field(description="Allow replacing a live datetime/decimal/ObjectId with a different type, e.g. an ISO string (logged). Off by default; send dates as {\"$date\": ...} instead.")] = False,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Start tracking live records (record or all_records), or restore documents from a
    `cfg_export` artifact via from_export (writes them back through the drift-guarded bulk-commit
    path). dry_run=true previews either form (would_import / per-record delta) without writing."""
    return _call(
        "import",
        {
            "record": record,
            "all_records": all_records,
            "export": from_export,
            "dry_run": dry_run,
            "message": message,
            "allow_secret": allow_secret,
            "allow_type_change": allow_type_change,
            "no_validate": no_validate,
        },
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool()
def cfg_export(
    record: Annotated[str | None, Field(description="Optional collection:id to export one record; omit to export every configured collection.")] = None,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Read-only snapshot of live documents into a portable, re-importable artifact. Pass a
    record for one, or omit it to export every configured collection. Each item is stamped with
    its cfgit head seq/oid. Feed the result back to cfg_import(from_export=...) to restore."""
    return _call("export", {"record": record}, config_file=config_file, env=env, author=author)


@mcp.tool()
def cfg_diff(
    record: Annotated[str, Field(description="Record address as collection:id, e.g. agent_configs:refund_resolution.")],
    a: Annotated[str, Field(description="Left ref (default =HEAD). Refs: =HEAD, =live, @<seq>, or an oid prefix.")] = "=HEAD",
    b: Annotated[str, Field(description="Right ref (default =live). Refs: =HEAD, =live, @<seq>, or an oid prefix.")] = "=live",
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Show the field-level diff of a record between two refs."""
    return _call(
        "diff",
        {"record": record, "a": a, "b": b},
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool()
def cfg_impact(
    record: Annotated[str, Field(description="Record address as collection:id, e.g. agent_configs:refund_resolution.")],
    a: Annotated[str, Field(description="Left ref (default =HEAD). Refs: =HEAD, =live, @<seq>, or an oid prefix.")] = "=HEAD",
    b: Annotated[str, Field(description="Right ref (default =live). Refs: =HEAD, =live, @<seq>, or an oid prefix.")] = "=live",
    doc_json: Annotated[dict[str, Any] | str | None, Field(description="A proposed full document you have not written yet. The report then compares =live to it (impact before the write). Omit to compare two stored refs.")] = None,
    use_llm: Annotated[bool, Field(description="Add LLM narration of the change (sends the redacted diff to the configured provider; needs its API key and [connections].share_with_ai).")] = False,
    provider: Annotated[str | None, Field(description="Override the AI provider (claude, openai, gemini); defaults to [connections].ai_provider.")] = None,
    model: Annotated[str | None, Field(description="Override the provider model id.")] = None,
    against: Annotated[list[str] | str | None, Field(description="Scope narration to these related records (collection:id, repeatable or comma-separated) instead of the whole system.")] = None,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """What a change touches: changed paths, risk, other records that mention this id, and
    file:line places code reads it (collection code_refs). Default compares =HEAD to =live
    (drift). Pass doc_json (a proposed full document) to see the impact of a change BEFORE
    writing it. use_llm adds provider narration (opt-in)."""
    return _call(
        "impact",
        {
            "record": record,
            "a": a,
            "b": b,
            "doc": doc_json,
            "use_llm": use_llm,
            "provider": provider,
            "model": model,
            "against": against,
        },
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool()
def cfg_commit(
    record: Annotated[str, Field(description="Record address as collection:id, e.g. agent_configs:refund_resolution.")],
    doc_json: Annotated[dict[str, Any] | str, Field(description="The FULL document (object or JSON string): commit replaces the whole record. Start from cfg_show ref=\"=live\" (Extended JSON) and edit that. For a partial edit use cfg_set.")],
    message: Annotated[str, Field(description="Why you are making this change (stored in history).", min_length=1)],
    expected_live_oid: Annotated[str | None, Field(description="`oid` from the cfg_show ref=\"=live\" you edited. If live changed since, the commit refuses with stale_base instead of overwriting the newer change. Required; pass null only when you deliberately overwrite without reading.")],
    allow_secret: Annotated[bool, Field(description="Allow committing values that match secret-deny rules (logged). Off by default.")] = False,
    allow_type_change: Annotated[bool, Field(description="Allow replacing a live datetime/decimal/ObjectId with a different type, e.g. an ISO string (logged). Off by default; send dates as {\"$date\": ...} instead.")] = False,
    allow_remove_fields: Annotated[bool, Field(description="Allow the commit to delete top-level fields live has but doc_json leaves out. Off by default: a partial doc is refused with state fields_removed.")] = False,
    branch: Annotated[str | None, Field(description="Commit to this branch instead of main (branch commit; does not mutate runtime).")] = None,
    dry_run: Annotated[bool, Field(description="Preview the change and return the would-be result without writing anything.")] = False,
    no_validate: Annotated[bool, Field(description="Skip the collection validator for an emergency write (recorded in history). Off by default.")] = False,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Replace a record with a full document (drift-guarded, versioned). Read it first with
    cfg_show ref="=live", edit that doc, and pass its oid as expected_live_oid. dry_run=true
    returns state="would_commit" with the field-level delta (on a branch: against the branch's
    current draft), the records and code that reference this record, and writes nothing."""
    return _call(
        "commit",
        {
            "record": record,
            "doc": doc_json,
            "message": message,
            "allow_secret": allow_secret,
            "allow_type_change": allow_type_change,
            "allow_remove_fields": allow_remove_fields,
            "expected_live_oid": expected_live_oid,
            "branch": branch,
            "dry_run": dry_run,
            "no_validate": no_validate,
        },
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool()
def cfg_bulk_commit(
    items: Annotated[
        list[dict[str, Any]] | dict[str, Any] | str,
        Field(description="Records to commit as one batch: a list of {record, doc}, a {collection:id: doc} map, or a JSON string of either. Each doc is a FULL document."),
    ],
    message: Annotated[str, Field(description="Why you are making this change (stored in history).", min_length=1)],
    allow_remove_fields: Annotated[bool, Field(description="Allow docs to delete top-level fields live has. Off by default: any partial doc refuses the whole batch with state fields_removed.")] = False,
    allow_secret: Annotated[bool, Field(description="Allow committing values that match secret-deny rules (logged). Off by default.")] = False,
    allow_type_change: Annotated[bool, Field(description="Allow replacing a live datetime/decimal/ObjectId with a different type, e.g. an ISO string (logged). Off by default; send dates as {\"$date\": ...} instead.")] = False,
    branch: Annotated[str | None, Field(description="Commit to this branch instead of main.")] = None,
    dry_run: Annotated[bool, Field(description="Preview the change and return the would-be result without writing anything.")] = False,
    no_validate: Annotated[bool, Field(description="Skip the collection validator for an emergency write (recorded in history). Off by default.")] = False,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Commit multiple full documents as one batch intent.

    `items` may be either:
    [{"record":"collection:id","doc":{...}}, ...]
    {"collection:id": {...}, ...}, or a JSON string in either shape.

    Set dry_run=true to preview every record's delta (would_commit / noop / changed_outside_cfgit)
    without writing — recommended before a collection-scale replace.
    """
    return _call(
        "bulk_commit",
        {
            "items": items,
            "message": message,
            "allow_remove_fields": allow_remove_fields,
            "allow_secret": allow_secret,
            "allow_type_change": allow_type_change,
            "branch": branch,
            "dry_run": dry_run,
            "no_validate": no_validate,
        },
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool()
def cfg_set(
    record: Annotated[str, Field(description="Record address as collection:id, e.g. agent_configs:refund_resolution.")],
    assignments: Annotated[
        dict[str, Any] | list[dict[str, Any] | str] | str,
        Field(
            description=(
                "Edits as a dotted-path→value map (e.g. {\"enabled\": true, \"retry.max\": 3}; preferred),"
                " a list of {field, value, op} objects (op: set | append | remove) or of \"field=value\" strings,"
                " or one \"field=value other=value\" string (each value is read as JSON when it parses, else as text)."
                " List edits in a map: {\"orgs+=\": \"abc\"} appends if absent, {\"orgs-=\": \"abc\"} removes every match;"
                " a list value applies to each element. Dates/decimals as Extended JSON ({\"$date\": ...})."
            )
        ),
    ],
    message: Annotated[str, Field(description="Why you are making this change (stored in history).", min_length=1)],
    allow_secret: Annotated[bool, Field(description="Allow committing values that match secret-deny rules (logged). Off by default.")] = False,
    allow_type_change: Annotated[bool, Field(description="Allow replacing a live datetime/decimal/ObjectId with a different type, e.g. an ISO string (logged). Off by default; send dates as {\"$date\": ...} instead.")] = False,
    dry_run: Annotated[bool, Field(description="Preview the change and return the would-be result without writing anything.")] = False,
    no_validate: Annotated[bool, Field(description="Skip the collection validator for an emergency write (recorded in history). Off by default.")] = False,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Partial edit: set fields by dotted path, append to / remove from arrays. Computed from
    the current live doc atomically (no read needed; a concurrent write returns stale_base, just
    rerun). Drift-guarded and versioned. dry_run=true previews the delta and references."""
    return _call(
        "set",
        {
            "record": record,
            "assignments": assignments,
            "message": message,
            "allow_secret": allow_secret,
            "allow_type_change": allow_type_change,
            "dry_run": dry_run,
            "no_validate": no_validate,
        },
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool()
def cfg_log(
    record: Annotated[str, Field(description="Record address as collection:id, e.g. agent_configs:refund_resolution.")],
    limit: Annotated[int, Field(description="Max number of history entries to return.")] = 20,
    since: Annotated[str | None, Field(description="Only entries recorded at/after this ISO date/time, or a relative 7d / 12h.")] = None,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """List the commit history of a record, newest first. Each entry has seq, oid, op, author,
    recorded_at, message, tags and `changes` (field-level diff vs the previous version)."""
    return _call(
        "log",
        {"record": record, "limit": limit, "since": since},
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool()
def cfg_recent_history(
    limit: Annotated[int, Field(description="Max number of recent commits to return across all records.")] = 50,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Return recent cfgit history entries across all configured records."""
    return _call(
        "recent_history",
        {"limit": limit},
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool()
def cfg_show(
    record: Annotated[str, Field(description="Record address as collection:id, e.g. agent_configs:refund_resolution.")],
    ref: Annotated[str, Field(description="Which version: =HEAD (last recorded), =live (what the database has now), @<seq>, tag:<name>, or an oid prefix.")] = "=HEAD",
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """A record's document at a ref, as Extended JSON ({"$date": ...}, {"$numberDecimal": ...},
    {"$oid": ...}) so it can be edited and sent back to cfg_commit unchanged in type. `oid` is
    that version's hash: pass it as cfg_commit's expected_live_oid when ref is =live."""
    return _call(
        "show",
        {"record": record, "ref": ref},
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool()
def cfg_add(
    record: Annotated[str, Field(description="Record address as collection:id, e.g. feature_flags:new_router.")],
    doc_json: Annotated[dict[str, Any] | str, Field(description="The new document (object or JSON string). The id field and live_when values are filled in. Dates/decimals as Extended JSON.")],
    message: Annotated[str, Field(description="Why you are creating this record (stored in history).", min_length=1)],
    allow_secret: Annotated[bool, Field(description="Allow committing values that match secret-deny rules (logged). Off by default.")] = False,
    dry_run: Annotated[bool, Field(description="Validate and return the would-be version without writing anything.")] = False,
    no_validate: Annotated[bool, Field(description="Skip the collection validator for an emergency write (recorded in history). Off by default.")] = False,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Create a record: insert the live doc and record version 1 in one transaction. Refuses if
    a live doc with that id exists. A record removed with cfg_rm can be added again."""
    return _call(
        "add",
        {
            "record": record,
            "doc": doc_json,
            "message": message,
            "allow_secret": allow_secret,
            "dry_run": dry_run,
            "no_validate": no_validate,
        },
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool()
def cfg_promote(
    from_env: Annotated[str, Field(description="Source environment to copy from, e.g. dev.")],
    to_env: Annotated[str, Field(description="Target environment to write to, e.g. prod. Its identity, permissions and validation apply.")],
    message: Annotated[str, Field(description="Why you are promoting (stored in the target's history).", min_length=1)],
    record: Annotated[str | None, Field(description="Record address as collection:id. Omit when promoting a tag.")] = None,
    ref: Annotated[str, Field(description="Source version: =live (default; refused with source_drifted if the source was changed outside cfgit), =HEAD, @<seq>, tag:<name>, or an oid prefix.")] = "=live",
    tag: Annotated[str | None, Field(description="Promote every record carrying this tag in the source env (preflighted batch).")] = None,
    dry_run: Annotated[bool, Field(description="Return the field-level diff against the target and the impact, without writing.")] = False,
    allow_secret: Annotated[bool, Field(description="Allow committing values that match secret-deny rules (logged). Off by default.")] = False,
    allow_type_change: Annotated[bool, Field(description="Allow replacing a live datetime/decimal/ObjectId with a different type (logged). Off by default.")] = False,
    no_validate: Annotated[bool, Field(description="Skip the collection validator for an emergency write (recorded in history). Off by default.")] = False,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Copy a record's version (or every record with a tag) from one env to another through the
    target's normal commit/add path. promote_ignore, ignored and secret fields keep the target's
    values; the target history records where the version came from. Preview with dry_run first."""
    return _call(
        "promote",
        {
            "record": record,
            "from_env": from_env,
            "ref": ref,
            "tag": tag,
            "message": message,
            "dry_run": dry_run,
            "allow_secret": allow_secret,
            "allow_type_change": allow_type_change,
            "no_validate": no_validate,
        },
        config_file=config_file,
        env=to_env,
        author=author,
    )


@mcp.tool()
def cfg_rm(
    record: Annotated[str, Field(description="Record address as collection:id, e.g. feature_flags:old_flag.")],
    message: Annotated[str, Field(description="Why you are deleting it (stored in history).", min_length=1)],
    dry_run: Annotated[bool, Field(description="Preview: state would_delete, or blocked_by_references with what references it. Writes nothing.")] = False,
    force: Annotated[bool, Field(description="Delete even if other records or code mention this id. Off by default.")] = False,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Delete a record's live doc and record a tombstone version carrying the last doc.
    Refuses (state=blocked_by_references, also on dry_run) when other records or code
    (code_refs) mention the id, unless force. cfg_restore with record + ref "@<seq>" brings it back."""
    return _call(
        "rm",
        {"record": record, "message": message, "dry_run": dry_run, "force": force},
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool()
def cfg_adopt(
    record: Annotated[str | None, Field(description="Record address as collection:id, e.g. agent_configs:refund_resolution.")] = None,
    all_records: Annotated[bool, Field(description="Adopt drift for every tracked record instead of a single one.")] = False,
    message: Annotated[str, Field(description="Why you are accepting this change (stored in history).", min_length=1)] = "adopt drift",
    dry_run: Annotated[bool, Field(description="Preview: each drifted record's change from =HEAD to =live (state would_adopt). Writes nothing.")] = False,
    allow_secret: Annotated[bool, Field(description="Allow committing values that match secret-deny rules (logged). Off by default.")] = False,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Accept an out-of-band live change: record the current live doc as a new version
    (record or all_records). Inspect it first with cfg_diff(a="=HEAD", b="=live"). To throw the
    change away instead, use cfg_restore(record, ref="=HEAD", discard_drift=true)."""
    return _call(
        "adopt",
        {
            "record": record,
            "all_records": all_records,
            "message": message,
            "allow_secret": allow_secret,
            "dry_run": dry_run,
        },
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool()
def cfg_restore(
    record: Annotated[
        str | None,
        Field(description="Optional collection:id to restore one record; omit for a system-wide restore."),
    ] = None,
    ref: Annotated[
        str | None,
        Field(description="Restore this record to this ref (=HEAD, @<seq>, tag:<name>, or an oid prefix)."),
    ] = None,
    as_of: Annotated[
        str | None,
        Field(description="Restore the system to its state at this ISO-8601 timestamp."),
    ] = None,
    tag: Annotated[
        str | None,
        Field(description="Restore the system to the version labelled with this tag."),
    ] = None,
    dry_run: Annotated[
        bool,
        Field(description="Preview (record or system): what would be restored, with field-level changes for a single record. Writes nothing."),
    ] = False,
    message: Annotated[
        str,
        Field(description="Why you are restoring (stored in history).", min_length=1),
    ] = "restore",
    discard_drift: Annotated[
        bool,
        Field(description="Single record only: overwrite a live doc that was changed outside cfgit (otherwise it refuses with changed_outside_cfgit). The discarded doc is kept in the history entry's meta.discarded_drift."),
    ] = False,
    no_validate: Annotated[bool, Field(description="Skip the collection validator for an emergency write (recorded in history). Off by default.")] = False,
    config_file: Annotated[
        str | None,
        Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1."),
    ] = None,
    env: Annotated[
        str,
        Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database."),
    ] = "dev",
    author: Annotated[
        str | None,
        Field(
            description="Author attribution hint. Ignored/rejected in authenticated/enforced identity"
            " modes where a verified identity is required."
        ),
    ] = None,
) -> dict[str, Any]:
    """Restore one record (record + ref) or the whole system (tag or as_of) to a prior version,
    through the drift-guarded write path. A system restore never deletes: records created after
    the target point are reported (not_in_tag / did_not_exist) and left live; use cfg_rm for them.
    Preview with dry_run first."""
    return _call(
        "restore",
        {
            "record": record,
            "ref": ref,
            "as_of": as_of,
            "tag": tag,
            "dry_run": dry_run,
            "message": message,
            "discard_drift": discard_drift,
            "no_validate": no_validate,
        },
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool()
def cfg_tag(
    name: Annotated[str, Field(description="A new tag name. A name already in use is refused unless force.")],
    force: Annotated[bool, Field(description="Reuse an existing tag name (moves the rollback point to the current versions).")] = False,
    config_file: Annotated[
        str | None,
        Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1."),
    ] = None,
    env: Annotated[
        str,
        Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database."),
    ] = "dev",
    author: Annotated[
        str | None,
        Field(
            description="Author attribution hint. Ignored/rejected in authenticated/enforced identity"
            " modes where a verified identity is required."
        ),
    ] = None,
) -> dict[str, Any]:
    """Label every record's current version with a tag: a rollback point for
    cfg_restore(tag=...) and a release set for cfg_promote(tag=...)."""
    return _call("tag", {"name": name, "force": force}, config_file=config_file, env=env, author=author)


@mcp.tool()
def cfg_branch_list(
    config_file: Annotated[
        str | None,
        Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1."),
    ] = None,
    env: Annotated[
        str,
        Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database."),
    ] = "dev",
    author: Annotated[
        str | None,
        Field(
            description="Author attribution hint. Ignored/rejected in authenticated/enforced identity"
            " modes where a verified identity is required."
        ),
    ] = None,
) -> dict[str, Any]:
    """List cfgit branches (requires [branches] enabled)."""
    return _call("branch_list", {}, config_file=config_file, env=env, author=author)


@mcp.tool()
def cfg_branch_create(
    name: Annotated[str, Field(description="Name of the new branch.")],
    from_branch: Annotated[
        str,
        Field(description="Branch to fork from (defaults to the default branch, usually main)."),
    ] = "main",
    message: Annotated[
        str | None,
        Field(description="Human-readable commit/operation message."),
    ] = None,
    config_file: Annotated[
        str | None,
        Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1."),
    ] = None,
    env: Annotated[
        str,
        Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database."),
    ] = "dev",
    author: Annotated[
        str | None,
        Field(
            description="Author attribution hint. Ignored/rejected in authenticated/enforced identity"
            " modes where a verified identity is required."
        ),
    ] = None,
) -> dict[str, Any]:
    """Create a draft branch (writes branch metadata only; does not mutate runtime)."""
    return _call(
        "branch_create",
        {"name": name, "from_branch": from_branch, "message": message},
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool()
def cfg_branch_delete(
    name: Annotated[str, Field(description="Name of the branch to delete.")],
    dry_run: Annotated[bool, Field(description="Show what would be deleted (draft commits, records touched); delete nothing.")] = False,
    config_file: Annotated[
        str | None,
        Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1."),
    ] = None,
    env: Annotated[
        str,
        Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database."),
    ] = "dev",
    author: Annotated[
        str | None,
        Field(
            description="Author attribution hint. Ignored/rejected in authenticated/enforced identity"
            " modes where a verified identity is required."
        ),
    ] = None,
) -> dict[str, Any]:
    """Delete a draft branch and its branch commits."""
    return _call("branch_delete", {"name": name, "dry_run": dry_run}, config_file=config_file, env=env, author=author)


@mcp.tool()
def cfg_branch_diff(
    range: Annotated[str, Field(description="Branch comparison range as base..head, e.g. 'main..feature'.")],
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Compare a branch against another branch (or main) at the record level."""
    return _call("branch_diff", {"range": range}, config_file=config_file, env=env, author=author)


@mcp.tool()
def cfg_branch_log(
    branch: Annotated[str, Field(description="Branch name to show history for.")],
    limit: Annotated[int, Field(description="Max number of commits to return.")] = 20,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """List the commit history of a branch."""
    return _call("branch_log", {"branch": branch, "limit": limit}, config_file=config_file, env=env, author=author)


@mcp.tool()
def cfg_pr_create(
    head: Annotated[str, Field(description="The source (head) branch containing the draft commits.")],
    message: Annotated[str, Field(description="Human-readable commit/operation message.")],
    base: Annotated[str, Field(description="The target (base) branch to merge into (defaults to the default branch, usually main).")] = "main",
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Open a cfgit pull request from a head branch into a base branch."""
    return _call(
        "pr_create",
        {"base": base, "head": head, "message": message},
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool()
def cfg_pr_list(
    status: Annotated[str | None, Field(description="Filter by PR status, e.g. 'open' or 'closed'; omit for all.")] = None,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """List cfgit pull requests."""
    return _call("pr_list", {"status": status}, config_file=config_file, env=env, author=author)


@mcp.tool()
def cfg_pr_show(
    id: Annotated[str, Field(description="The pull request id (e.g. pr_abc123).")],
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Show a cfgit pull request: its base/head branches, status and the records it touches.
    Use cfg_branch_diff(range="<base>..<head>") for the field-level changes."""
    return _call("pr_show", {"id": id}, config_file=config_file, env=env, author=author)


@mcp.tool()
def cfg_pr_close(
    id: Annotated[str, Field(description="The pull request id (e.g. pr_abc123).")],
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Close a cfgit pull request without merging."""
    return _call("pr_close", {"id": id}, config_file=config_file, env=env, author=author)


@mcp.tool()
def cfg_pr_merge(
    id: Annotated[str, Field(description="The pull request id to merge.")],
    message: Annotated[str | None, Field(description="Human-readable commit/operation message.")] = None,
    dry_run: Annotated[bool, Field(description="Run every merge check (stale, drift, validation) and return each record's change against live (state would_merge). Writes nothing.")] = False,
    no_validate: Annotated[bool, Field(description="Skip the collection validator for an emergency write (recorded in history). Off by default.")] = False,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Merge an open PR through the shared action layer.

    Multi-record PRs use the adapter batch-atomic merge path. If that guarantee
    is unavailable, the envelope returns `atomicity_unavailable` and runtime is
    left unchanged.
    """
    return _call(
        "pr_merge", {"id": id, "message": message, "dry_run": dry_run, "no_validate": no_validate},
        config_file=config_file, env=env, author=author,
    )


@mcp.tool()
def cfg_fsck(
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml (e.g. dev, prod). Selects the target database.")] = "dev",
    author: Annotated[str | None, Field(description="Author attribution hint. Ignored/rejected in authenticated/enforced identity modes where a verified identity is required.")] = None,
) -> dict[str, Any]:
    """Check cfgit history/heads integrity and report any inconsistencies."""
    return _call("fsck", {}, config_file=config_file, env=env, author=author)


@mcp.tool()
def cfg_identity_hash(
    token: Annotated[
        str,
        Field(
            description="Raw identity token string to hash into a sha256 identity;"
            f" must be at least {MIN_TOKEN_LENGTH} characters."
        ),
    ],
) -> dict[str, Any]:
    """Hash a private identity token for .cfg.toml setup.

    Prefer the local CLI for real human secrets:
    `printf '%s' '<token>' | cfg identity-hash --stdin`.
    """
    raw = token.strip()
    if len(raw) < MIN_TOKEN_LENGTH:
        return {
            "status": "error",
            "code": actions.EXIT_ARG,
            "message": f"identity token must be at least {MIN_TOKEN_LENGTH} characters",
            "data": None,
        }
    hashed = hash_token(raw)
    return {
        "status": "ok",
        "code": actions.EXIT_OK,
        "message": "",
        "data": {
            "sha256": hashed,
            "fingerprint": hashed[7:12],
            "warning": "the raw token passed to this MCP tool may be visible to the MCP client; prefer local CLI for real secrets",
        },
    }


@mcp.tool()
def cfg_check_update(
    snooze_days: Annotated[
        int | None,
        Field(description="Snooze the update reminder for this many days (e.g. 30). Omit to check now."),
    ] = None,
) -> dict[str, Any]:
    """Check PyPI for a newer cfgit release. Call this at the start of a cfgit session; if
    `data.update_available` is true and not `data.snoozed`, tell the user the new version and
    offer to upgrade (`pip install -U cfgit`) or to snooze. NEVER upgrade for them.

    Pass `snooze_days` (e.g. 30) to record a "don't ask again for N days" snooze when the user
    asks to be reminded later. Best-effort and fail-silent; honors CFGIT_NO_UPDATE_CHECK.
    """
    from cfg import update

    if snooze_days is not None:
        return {"status": "ok", "code": actions.EXIT_OK, "message": "", "data": update.snooze(snooze_days)}
    return {"status": "ok", "code": actions.EXIT_OK, "message": "", "data": update.check(force=True).to_json()}


def _call(
    name: str,
    payload: dict[str, Any],
    *,
    config_file: str | None,
    env: str,
    author: str | None,
) -> dict[str, Any]:
    record = payload.get("record") if isinstance(payload, dict) else None
    seen: dict[str, Any] = {}
    result = actions.envelope(_call_inner, name, payload, config_file, env, author, seen, record=record, env_name=env)
    engine = seen.get("engine")
    if engine is not None and name in _WRITE_ACTIONS and not (isinstance(payload, dict) and payload.get("dry_run")):
        env_cfg = engine.config.envs[engine.env]
        if env_cfg.needs_approval:
            # nothing in MCP can approve on the user's behalf: make every write to such an env say so
            result.setdefault("warnings", []).append(
                f"env {engine.env!r} is marked needs_approval: confirm with the user before writing here, "
                "and preview with dry_run first"
                + (" (identity mode is open, so this write is not attributed to a verified identity)"
                   if env_cfg.identity.mode == "open" else "")
            )
    return result


_WRITE_ACTIONS = {
    "import", "commit", "bulk_commit", "set", "add", "rm", "promote", "adopt", "restore", "tag",
    "pr_merge", "init",
}


def _startup_config() -> Path | None:
    """The config this server process started with: CFG_CONFIG, else ./.cfg.toml or the
    nearest parent's. None when there is none (then a tool call must name one)."""
    from cfg.core.config import _resolve_config_path

    try:
        return _resolve_config_path(None)
    except FileNotFoundError:
        return None


_PINNED_CONFIG = _startup_config()


def _pinned(config_file: str | None) -> str | None:
    """A tool call must not point the server at another .cfg.toml (and so at other
    databases): one argument from a confused or prompt-injected agent would redirect every
    write. Only the startup config is used unless the operator opts in."""
    if config_file is None or _PINNED_CONFIG is None or os.environ.get("CFGIT_MCP_ALLOW_CONFIG_OVERRIDE") == "1":
        return config_file
    if Path(config_file).expanduser().resolve() != _PINNED_CONFIG:
        raise ValueError(
            f"this cfgit MCP server is pinned to {_PINNED_CONFIG}; config_file={config_file!r} is refused. "
            "Omit config_file, or restart the server with CFG_CONFIG (or "
            "CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1 to allow any config)."
        )
    return config_file


def _call_inner(
    name: str,
    payload: dict[str, Any],
    config_file: str | None,
    env: str,
    author: str | None,
    seen: dict[str, Any] | None = None,
) -> tuple[Any, int]:
    engine = actions.make_engine(ActionContext(config_file=_pinned(config_file), env=env, author=author))
    if seen is not None:
        seen["engine"] = engine
    return actions.run_named_action(name, engine, payload)


def _forbid_unknown_arguments(server: Any) -> None:
    """Reject arguments a tool does not declare instead of dropping them. FastMCP 1.x ignores
    extras, so an agent passing `dry_run` to a tool without one (or `branch` to cfg_set) got a
    real write while believing it previewed. Each tool's argument model is swapped for a strict
    subclass and its advertised schema gains `additionalProperties: false`.
    NOTE(#26): uses FastMCP 1.x internals; redo this when porting to the MCP 2.x SDK."""
    from pydantic import ConfigDict

    for tool in server._tool_manager._tools.values():
        base = tool.fn_metadata.arg_model
        strict = type(base.__name__, (base,), {"model_config": ConfigDict(**base.model_config, extra="forbid")})
        tool.fn_metadata.arg_model = strict
        tool.parameters = strict.model_json_schema(by_alias=True)


_forbid_unknown_arguments(mcp)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
