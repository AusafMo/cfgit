# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""MCP server for cfgit."""
from __future__ import annotations

import inspect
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
try:  # pragma: no cover - mcp before 1.9 has no tool annotations
    from mcp.types import ToolAnnotations
except ImportError:  # pragma: no cover
    ToolAnnotations = None  # type: ignore[assignment,misc]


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
            f"{base}\nFix (pipx): pipx inject cfgit 'mcp>=1.10,<2'\n"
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
1. cfg_status lists every record with its state (use it to find records; changed_outside_cfgit
   = someone wrote outside cfgit), cfg_diff to look.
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
7. Releases: cfg_tag a rollback point (cfg_tag with no name lists tags), cfg_promote(from_env, to_env, record or tag) to copy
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


def _hints(
    title: str, *, read_only: bool, destructive: bool = False, idempotent: bool = True, open_world: bool = False
) -> dict[str, Any]:
    """Tool title plus MCP behaviour hints, so clients can tell reads from writes before calling.
    destructive means it can overwrite or delete data (live docs or branch drafts); open_world
    means it can reach a service outside the configured databases (an AI provider, PyPI).
    An older mcp that predates titles or annotations (kept by `pipx upgrade`) gets what it supports."""
    hints: dict[str, Any] = {}
    if "title" in _TOOL_PARAMS:
        hints["title"] = title
    if "annotations" in _TOOL_PARAMS and ToolAnnotations is not None:
        hints["annotations"] = ToolAnnotations(
            title=title,
            readOnlyHint=read_only,
            destructiveHint=False if read_only else destructive,
            idempotentHint=idempotent,
            openWorldHint=open_world,
        )
    return hints


_TOOL_PARAMS = set(inspect.signature(FastMCP.tool).parameters)


@mcp.tool(**_hints('Show identity and target database', read_only=True))
def cfg_whoami(
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Report who cfgit will record as the author, which env and database calls go to, your permission
    role, and the identity mode (open, authenticated or enforced). Read-only. Call it first in a session, or
    when a write is refused as forbidden, to see why."""
    return _call("whoami", {}, config_file=config_file, env=env, author=author)


@mcp.tool(**_hints('Initialize cfgit history', read_only=False))
def cfg_init(
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Create cfgit's history and head storage (and branch refs, when [branches] is enabled) in the env's
    database. Writes only cfgit's own bookkeeping tables or collections, never your records, and is
    safe to rerun. Use it once per env before cfg_import; cfg_whoami and cfg_status work without it."""
    return _call("init", {}, config_file=config_file, env=env, author=author)


@mcp.tool(**_hints('List records and drift', read_only=True))
def cfg_status(
    record: Annotated[str | None, Field(description="Optional record as collection:id (e.g. agent_configs:planner) to check just that one; omit for every record.")] = None,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """List every record in the configured collections with its state; use it to find records and
    their ids. States: clean, changed_outside_cfgit (someone wrote the database outside cfgit),
    new (live but not tracked yet: cfg_import it), missing (gone from the database), deleted
    (removed with cfg_rm). Read-only. Run it before any write; then cfg_diff a drifted record to see
    what changed, and cfg_adopt or cfg_restore(discard_drift=true) to resolve it."""
    return _call("status", {"record": record}, config_file=config_file, env=env, author=author)


@mcp.tool(**_hints('Preflight check before tracking', read_only=True))
def cfg_doctor(
    record: Annotated[str | None, Field(description="Optional record as collection:id (e.g. agent_configs:planner) to check just that one; omit for every record.")] = None,
    large_field_bytes: Annotated[int, Field(description="Flag fields larger than this many bytes (default 20000).")] = 20000,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Read-only preflight before cfg_import or a first commit: per collection, reports values that
    match secret-deny rules, oversized fields and id-key problems, with paste-ready secret_fields /
    ignore_fields snippets for .cfg.toml. Writes nothing. Use it on a new collection or env; for
    drift on records already tracked, use cfg_status."""
    return _call(
        "doctor",
        {"record": record, "large_field_bytes": large_field_bytes},
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool(**_hints('Start tracking live records', read_only=False, destructive=True))
def cfg_import(
    record: Annotated[str | None, Field(description="Record address as collection:id, e.g. agent_configs:refund_resolution.")] = None,
    all_records: Annotated[bool, Field(description="Import every record in every configured collection instead of one record.")] = False,
    from_export: Annotated[dict[str, Any] | list[dict[str, Any]] | None, Field(description="A cfg_export artifact (dict or list) to restore documents from, via the drift-guarded bulk path.")] = None,
    dry_run: Annotated[bool, Field(description="Preview the change and return the would-be result without writing anything.")] = False,
    no_validate: Annotated[bool, Field(description="Skip the collection validator for an emergency write (recorded in history). Off by default.")] = False,
    message: Annotated[str, Field(description="Why you are importing (stored as the history entry's message).")] = "initial import",
    allow_secret: Annotated[bool, Field(description="Allow committing values that match secret-deny rules (logged). Off by default.")] = False,
    allow_type_change: Annotated[bool, Field(description="Allow replacing a live datetime/decimal/ObjectId with a different type, e.g. an ISO string (logged). Off by default; send dates as {\"$date\": ...} instead.")] = False,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Start tracking: record each live doc as version 1 (record, or all_records for every configured
    collection). Records already tracked are skipped (state exists). It does not change live docs.
    With from_export it instead writes the documents of a cfg_export artifact back into the
    database through the drift-guarded bulk path, replacing live docs. Use cfg_adopt (not import)
    to keep an outside edit to a tracked record, and cfg_add to create a record. dry_run=true
    previews either form without writing."""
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


@mcp.tool(**_hints('Export live documents', read_only=True))
def cfg_export(
    record: Annotated[str | None, Field(description="Optional record as collection:id to export just that one; omit to export every configured collection.")] = None,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Read-only snapshot of live documents into a portable artifact you can store and later re-apply
    with cfg_import(from_export=...). Pass record for one, or omit it for every configured
    collection. Each item carries its cfgit head seq and oid. For one version of one record, use
    cfg_show instead."""
    return _call("export", {"record": record}, config_file=config_file, env=env, author=author)


@mcp.tool(**_hints('Diff two versions of a record', read_only=True))
def cfg_diff(
    record: Annotated[str, Field(description="Record address as collection:id, e.g. agent_configs:refund_resolution.")],
    a: Annotated[str, Field(description="Older side of the comparison (default =HEAD, the last recorded version). A ref: =HEAD, =live (the database now), @<seq> such as @3, tag:<name>, or an oid prefix.")] = "=HEAD",
    b: Annotated[str, Field(description="Newer side of the comparison (default =live, the database now). Same ref forms as a.")] = "=live",
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Field-level diff of one record between two refs. Read-only. Defaults compare the last recorded
    version (=HEAD) to the database now (=live), which shows exactly what changed outside cfgit.
    Compare history with refs like a="@3", b="=HEAD", or a tag ("tag:release-1"). For what a change
    affects (references, code, risk) use cfg_impact; for a whole document use cfg_show; for
    differences between branches use cfg_branch_diff."""
    return _call(
        "diff",
        {"record": record, "a": a, "b": b},
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool(**_hints('Check what a change affects', read_only=True, open_world=True))
def cfg_impact(
    record: Annotated[str, Field(description="Record address as collection:id, e.g. agent_configs:refund_resolution.")],
    a: Annotated[str, Field(description="Older side of the comparison (default =HEAD, the last recorded version). A ref: =HEAD, =live (the database now), @<seq> such as @3, tag:<name>, or an oid prefix.")] = "=HEAD",
    b: Annotated[str, Field(description="Newer side of the comparison (default =live, the database now). Same ref forms as a.")] = "=live",
    doc_json: Annotated[dict[str, Any] | str | None, Field(description="A proposed full document you have not written yet. The report then compares =live to it (impact before the write). Omit to compare two stored refs.")] = None,
    use_llm: Annotated[bool, Field(description="Add LLM narration of the change (sends the redacted diff to the configured provider; needs its API key and [connections].share_with_ai).")] = False,
    provider: Annotated[str | None, Field(description="AI provider for use_llm: claude, openai or gemini. Defaults to [connections].ai_provider.")] = None,
    model: Annotated[str | None, Field(description="Override the provider's model id, e.g. a cheaper model for a quick summary.")] = None,
    against: Annotated[list[str] | str | None, Field(description="Scope narration to these related records (collection:id, repeatable or comma-separated) instead of the whole system.")] = None,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Impact report for a change to one record: changed paths, a risk level, other records that
    mention this id, and file:line places in code that read it (the collection's code_refs).
    Read-only on the database. Default compares =HEAD to =live (the drift); pass doc_json, a
    proposed full document, to see the impact BEFORE writing it. use_llm=true adds a narrated
    summary and is the only part that leaves the machine: it sends the redacted diff to the
    configured AI provider. For the raw field diff, cfg_diff is cheaper."""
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


@mcp.tool(**_hints('Replace a whole record', read_only=False, destructive=True))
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
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Replace one record's live document with a full document you edited, and record it as a new
    version (drift-guarded, in one transaction). Use it when you have the whole doc: read it with
    cfg_show(ref="=live"), edit that, and pass its oid as expected_live_oid. For a few fields use
    cfg_set (no read needed); for many records at once use cfg_bulk_commit; to create a new record
    use cfg_add. A doc that drops fields live has is refused (fields_removed) unless
    allow_remove_fields. With branch, it writes a draft on that branch and leaves live alone.
    dry_run=true returns the delta and what references the record, and writes nothing."""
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


@mcp.tool(**_hints('Replace many records at once', read_only=False, destructive=True))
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
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Replace the live documents of many records in one call, each recorded as its own version. Use
    it for collection-scale edits or a coordinated change across records; for one record use
    cfg_commit (whole doc) or cfg_set (fields). items is [{"record": "collection:id", "doc": {...}},
    ...], a {"collection:id": {...}} map, or a JSON string of either; every doc is a FULL document.
    Every record is checked before anything is written: drift, a missing record, a secret or a doc
    that drops fields blocks the whole batch. Each record is then its own transaction, not one for
    the batch. dry_run=true previews each record (would_commit / noop / changed_outside_cfgit)
    without writing; do that first."""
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


@mcp.tool(**_hints('Edit fields in a record', read_only=False, destructive=True))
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
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Change some fields of one record in the live database and record it as a new version: set
    values by dotted path, append to or remove from arrays. The preferred tool for partial edits:
    it applies your edits to the current live doc atomically, so no cfg_show read is needed (a
    concurrent write returns stale_base; just rerun). Refuses if the record was changed outside
    cfgit (resolve with cfg_adopt or cfg_restore first). For a whole-document rewrite use
    cfg_commit; for many records, cfg_bulk_commit. dry_run=true previews the delta and references."""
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


@mcp.tool(**_hints("Show a record's history", read_only=True))
def cfg_log(
    record: Annotated[str, Field(description="Record address as collection:id, e.g. agent_configs:refund_resolution.")],
    limit: Annotated[int, Field(description="Most history entries to return, newest first.")] = 20,
    since: Annotated[str | None, Field(description="Only entries recorded at/after this ISO date/time, or a relative 7d / 12h.")] = None,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """A record's version history, newest first. Each entry has seq (use it as a ref: "@<seq>"), oid,
    op, author, recorded_at, message, tags and changes (the field-level diff from the previous
    version). Read-only. Use since and limit to narrow it. For recent changes across all records use
    cfg_recent_history; for a branch's drafts, cfg_branch_log."""
    return _call(
        "log",
        {"record": record, "limit": limit, "since": since},
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool(**_hints('Recent changes across records', read_only=True))
def cfg_recent_history(
    limit: Annotated[int, Field(description="Most history entries to return across all records, newest first.")] = 50,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """The newest history entries across every tracked record in the env (who changed what, when, and
    why), newest first. Read-only. Use it to answer "what changed recently"; for one record's full
    history use cfg_log, and for edits made outside cfgit use cfg_status."""
    return _call(
        "recent_history",
        {"limit": limit},
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool(**_hints('Show a record version', read_only=True))
def cfg_show(
    record: Annotated[str, Field(description="Record address as collection:id, e.g. agent_configs:refund_resolution.")],
    ref: Annotated[str, Field(description="Which version: =HEAD (last recorded), =live (what the database has now), @<seq>, tag:<name>, or an oid prefix.")] = "=HEAD",
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """One record's full document at a ref, as Extended JSON ({"$date": ...}, {"$numberDecimal": ...},
    {"$oid": ...}) so stored types survive an edit. Read-only. ref="=live" is the database now,
    "=HEAD" the last recorded version, "@<seq>" or "tag:<name>" an older one. The returned oid is
    that version's hash: pass it to cfg_commit as expected_live_oid. For a diff use cfg_diff; to
    find record ids use cfg_status."""
    return _call(
        "show",
        {"record": record, "ref": ref},
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool(**_hints('Create a record', read_only=False))
def cfg_add(
    record: Annotated[str, Field(description="Record address as collection:id, e.g. feature_flags:new_router.")],
    doc_json: Annotated[dict[str, Any] | str, Field(description="The new document (object or JSON string). The id field and live_when values are filled in. Dates/decimals as Extended JSON.")],
    message: Annotated[str, Field(description="Why you are creating this record (stored in history).", min_length=1)],
    allow_secret: Annotated[bool, Field(description="Allow committing values that match secret-deny rules (logged). Off by default.")] = False,
    dry_run: Annotated[bool, Field(description="Validate and return the would-be version without writing anything.")] = False,
    no_validate: Annotated[bool, Field(description="Skip the collection validator for an emergency write (recorded in history). Off by default.")] = False,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Create a new record: insert the document into the live database and record it as version 1 in
    one transaction. Refuses if a live doc with that id already exists (change it with cfg_set or
    cfg_commit; to start tracking an existing doc use cfg_import). A record removed with cfg_rm
    can be added again. dry_run=true validates and shows the would-be version without writing."""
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


@mcp.tool(**_hints('Promote a version between envs', read_only=False, destructive=True))
def cfg_promote(
    from_env: Annotated[str, Field(description="Source environment to copy from, e.g. dev.")],
    to_env: Annotated[str, Field(description="Target environment to write to, e.g. prod. Its identity, permissions and validation apply.")],
    message: Annotated[str, Field(description="Why you are promoting (stored in the target's history).", min_length=1)],
    record: Annotated[str | None, Field(description="Record as collection:id, e.g. agent_configs:planner. Omit when promoting a tag.")] = None,
    ref: Annotated[str, Field(description="Source version: =live (default; refused with source_drifted if the source was changed outside cfgit), =HEAD, @<seq>, tag:<name>, or an oid prefix.")] = "=live",
    tag: Annotated[str | None, Field(description="Promote every record carrying this tag in the source env (all are checked before any is written). Use instead of record.")] = None,
    dry_run: Annotated[bool, Field(description="Return the field-level diff against the target and the impact, without writing.")] = False,
    allow_secret: Annotated[bool, Field(description="Allow committing values that match secret-deny rules (logged). Off by default.")] = False,
    allow_type_change: Annotated[bool, Field(description="Allow replacing a live datetime/decimal/ObjectId with a different type (logged). Off by default.")] = False,
    no_validate: Annotated[bool, Field(description="Skip the collection validator for an emergency write (recorded in history). Off by default.")] = False,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Copy a record's version, or every record carrying a tag, from one env to another (for example
    dev to prod), writing the target's live database through its normal commit/add path with its
    permissions and validation. Fields listed in promote_ignore, ignored fields and secrets keep the
    target's values, and the target history records where the version came from. Refuses a source
    changed outside cfgit (source_drifted). Use cfg_commit or cfg_set to change one env directly.
    Always preview with dry_run=true and confirm with the user before writing to production."""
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


@mcp.tool(**_hints('Delete a record', read_only=False, destructive=True))
def cfg_rm(
    record: Annotated[str, Field(description="Record address as collection:id, e.g. feature_flags:old_flag.")],
    message: Annotated[str, Field(description="Why you are deleting it (stored in history).", min_length=1)],
    dry_run: Annotated[bool, Field(description="Preview: state would_delete, or blocked_by_references with what references it. Writes nothing.")] = False,
    force: Annotated[bool, Field(description="Delete even if other records or code mention this id. Off by default.")] = False,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Delete a record's live document and record a tombstone version that keeps the last doc, so it
    can be brought back with cfg_restore(record, ref="@<seq>") or re-created with cfg_add. Refuses
    (blocked_by_references, also on dry_run) while other records or code (code_refs) mention the id,
    unless force. Run dry_run=true first to see what references it."""
    return _call(
        "rm",
        {"record": record, "message": message, "dry_run": dry_run, "force": force},
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool(**_hints('Keep an outside edit', read_only=False))
def cfg_adopt(
    record: Annotated[str | None, Field(description="Record address as collection:id, e.g. agent_configs:refund_resolution.")] = None,
    all_records: Annotated[bool, Field(description="Adopt every record cfg_status shows as changed_outside_cfgit, instead of one record.")] = False,
    message: Annotated[str, Field(description="Why you are accepting this change (stored in history).", min_length=1)] = "adopt drift",
    dry_run: Annotated[bool, Field(description="Preview: each drifted record's change from =HEAD to =live (state would_adopt). Writes nothing.")] = False,
    allow_secret: Annotated[bool, Field(description="Allow committing values that match secret-deny rules (logged). Off by default.")] = False,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Accept a change someone made outside cfgit: record the current live doc as a new version so
    history matches the database again. It does not change the live data. Use it when cfg_status
    shows changed_outside_cfgit and the edit should stay; inspect it first with
    cfg_diff(a="=HEAD", b="=live"). To throw the edit away instead, use
    cfg_restore(record, ref="=HEAD", discard_drift=true). all_records adopts every drifted record."""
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


@mcp.tool(**_hints('Restore a recorded version', read_only=False, destructive=True))
def cfg_restore(
    record: Annotated[
        str | None,
        Field(description="Record as collection:id to restore one record (pair it with ref). Omit, and pass tag or as_of, to restore every record."),
    ] = None,
    ref: Annotated[
        str | None,
        Field(description="Version to restore the record to: =HEAD, @<seq> such as @3 (from cfg_log), tag:<name>, or an oid prefix."),
    ] = None,
    as_of: Annotated[
        str | None,
        Field(description="Restore every record to its state at this time, ISO-8601, e.g. 2026-11-28T09:00:00Z. Use instead of tag."),
    ] = None,
    tag: Annotated[
        str | None,
        Field(description="Restore every record to the version labelled with this tag (from cfg_tag). Use instead of as_of."),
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
        Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env."),
    ] = "dev",
    author: Annotated[
        str | None,
        Field(
            description="Who to record as the author, e.g. an email. Only used in open identity mode;"
            " authenticated and enforced modes record the verified identity instead and ignore or reject this."
        ),
    ] = None,
) -> dict[str, Any]:
    """Put a recorded version back into the live database and record it as a new version. One record:
    record + ref ("=HEAD", "@<seq>", "tag:<name>" or an oid prefix). Whole system: tag or as_of
    (ISO-8601). Use it to roll back, to undo a cfg_rm, or with ref="=HEAD" and discard_drift=true to
    throw away an edit made outside cfgit (the discarded doc is kept in history; without
    discard_drift a drifted record is refused). A system restore never deletes records created
    after the target point; it reports them for cfg_rm. Preview with dry_run=true first."""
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


@mcp.tool(**_hints('Tag versions or list tags', read_only=False))
def cfg_tag(
    name: Annotated[str | None, Field(description="Tag name to create, e.g. release-2026-11. A name already in use is refused unless force. Omit to list the existing tags.")] = None,
    force: Annotated[bool, Field(description="Reuse an existing tag name: adds the current versions to it, so it becomes the rollback point.")] = False,
    config_file: Annotated[
        str | None,
        Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1."),
    ] = None,
    env: Annotated[
        str,
        Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env."),
    ] = "dev",
    author: Annotated[
        str | None,
        Field(
            description="Who to record as the author, e.g. an email. Only used in open identity mode;"
            " authenticated and enforced modes record the verified identity instead and ignore or reject this."
        ),
    ] = None,
) -> dict[str, Any]:
    """With name: label every record's current version with that tag, creating a rollback point for
    cfg_restore(tag=...) and a release set for cfg_promote(tag=...). Writes only tag labels in
    history, never live data; an existing name is refused unless force. Without name: list the
    existing tags with how many record versions carry each (read-only)."""
    return _call("tag", {"name": name, "force": force}, config_file=config_file, env=env, author=author)


@mcp.tool(**_hints('List branches', read_only=True))
def cfg_branch_list(
    config_file: Annotated[
        str | None,
        Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1."),
    ] = None,
    env: Annotated[
        str,
        Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env."),
    ] = "dev",
    author: Annotated[
        str | None,
        Field(
            description="Who to record as the author, e.g. an email. Only used in open identity mode;"
            " authenticated and enforced modes record the verified identity instead and ignore or reject this."
        ),
    ] = None,
) -> dict[str, Any]:
    """List the branches (requires [branches] enabled in .cfg.toml): main plus each draft branch with
    its base branch, author and latest commit. Read-only. Branches hold draft commits that do not touch live
    data until a PR merges them; see one with cfg_branch_log or compare with cfg_branch_diff."""
    return _call("branch_list", {}, config_file=config_file, env=env, author=author)


@mcp.tool(**_hints('Create a draft branch', read_only=False))
def cfg_branch_create(
    name: Annotated[str, Field(description="Name of the new branch, e.g. lower-temp.")],
    from_branch: Annotated[
        str,
        Field(description="Branch to fork from; defaults to main (the live data)."),
    ] = "main",
    message: Annotated[
        str | None,
        Field(description="Optional note on what the branch is for, e.g. \"lower planner temperature\"."),
    ] = None,
    config_file: Annotated[
        str | None,
        Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1."),
    ] = None,
    env: Annotated[
        str,
        Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env."),
    ] = "dev",
    author: Annotated[
        str | None,
        Field(
            description="Who to record as the author, e.g. an email. Only used in open identity mode;"
            " authenticated and enforced modes record the verified identity instead and ignore or reject this."
        ),
    ] = None,
) -> dict[str, Any]:
    """Create a draft branch forked from from_branch (default main). Writes branch metadata only; live
    data is untouched. Then commit drafts to it with cfg_commit(branch=...) or
    cfg_bulk_commit(branch=...) and open a PR with cfg_pr_create. Refuses a name that already
    exists. Requires [branches] enabled."""
    return _call(
        "branch_create",
        {"name": name, "from_branch": from_branch, "message": message},
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool(**_hints('Delete a draft branch', read_only=False, destructive=True))
def cfg_branch_delete(
    name: Annotated[str, Field(description="Name of the branch to delete.")],
    dry_run: Annotated[bool, Field(description="Show what would be deleted (draft commits, records touched); delete nothing.")] = False,
    config_file: Annotated[
        str | None,
        Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1."),
    ] = None,
    env: Annotated[
        str,
        Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env."),
    ] = "dev",
    author: Annotated[
        str | None,
        Field(
            description="Who to record as the author, e.g. an email. Only used in open identity mode;"
            " authenticated and enforced modes record the verified identity instead and ignore or reject this."
        ),
    ] = None,
) -> dict[str, Any]:
    """Delete a draft branch and all its draft commits. Live data and main history are untouched, but
    the drafts are gone for good. Preview with dry_run=true to see the commits and records it would
    drop. To abandon a PR but keep the branch, use cfg_pr_close."""
    return _call("branch_delete", {"name": name, "dry_run": dry_run}, config_file=config_file, env=env, author=author)


@mcp.tool(**_hints('Compare two branches', read_only=True))
def cfg_branch_diff(
    range: Annotated[str, Field(description="Range as main..<branch>, e.g. main..lower-temp (only main as the base is supported).")],
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """What a draft branch would change, record by record, given as range "main..<branch>" (the only
    form supported): each record the branch changes, with its field-level differences from main.
    Read-only.
    Use it to review a branch or PR before cfg_pr_merge; for one record's versions use cfg_diff."""
    return _call("branch_diff", {"range": range}, config_file=config_file, env=env, author=author)


@mcp.tool(**_hints("Show a branch's commits", read_only=True))
def cfg_branch_log(
    branch: Annotated[str, Field(description="Branch name, e.g. lower-temp.")],
    limit: Annotated[int, Field(description="Most commits to return, newest first.")] = 20,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """The draft commits on one branch, newest first: the record each one changes, its message, author
    and time. Read-only. For
    a record's history on main use cfg_log; to see the net changes against another branch use
    cfg_branch_diff."""
    return _call("branch_log", {"branch": branch, "limit": limit}, config_file=config_file, env=env, author=author)


@mcp.tool(**_hints('Open a pull request', read_only=False, idempotent=False))
def cfg_pr_create(
    head: Annotated[str, Field(description="The branch holding the draft commits to merge, e.g. lower-temp.")],
    message: Annotated[str, Field(description="What the PR changes and why, e.g. \"Lower planner temperature\". Stored on the PR and used for the merged history entries.")],
    base: Annotated[str, Field(description="The branch to merge into; defaults to main (the live data).")] = "main",
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Open a cfgit pull request to merge the draft commits on head into base (default main). Writes PR
    metadata only; nothing reaches live data until cfg_pr_merge. Each call opens a new PR, so check
    cfg_pr_list for an open one first. Review it with cfg_pr_show and cfg_branch_diff."""
    return _call(
        "pr_create",
        {"base": base, "head": head, "message": message},
        config_file=config_file,
        env=env,
        author=author,
    )


@mcp.tool(**_hints('List pull requests', read_only=True))
def cfg_pr_list(
    status: Annotated[str | None, Field(description="Only PRs with this status: open, merged or closed. Omit for all.")] = None,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """List cfgit pull requests with their id, base and head branches, status, message and records,
    optionally filtered by
    status ("open", "merged" or "closed"). Read-only. Use an id with cfg_pr_show, cfg_pr_merge or
    cfg_pr_close."""
    return _call("pr_list", {"status": status}, config_file=config_file, env=env, author=author)


@mcp.tool(**_hints('Show a pull request', read_only=True))
def cfg_pr_show(
    id: Annotated[str, Field(description="The pull request id from cfg_pr_list, e.g. pr_1a2b3c4d5e6f.")],
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """One pull request: base and head branches, status, and the records it changes. Read-only. For
    the field-level changes use cfg_branch_diff(range="<base>..<head>"); to check it would merge
    cleanly, cfg_pr_merge(dry_run=true)."""
    return _call("pr_show", {"id": id}, config_file=config_file, env=env, author=author)


@mcp.tool(**_hints('Close a pull request', read_only=False))
def cfg_pr_close(
    id: Annotated[str, Field(description="The pull request id from cfg_pr_list, e.g. pr_1a2b3c4d5e6f.")],
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Close an open pull request without merging. Live data and the head branch are untouched (delete
    the branch separately with cfg_branch_delete). Refuses a PR that is not open."""
    return _call("pr_close", {"id": id}, config_file=config_file, env=env, author=author)


@mcp.tool(**_hints('Merge a pull request', read_only=False, destructive=True))
def cfg_pr_merge(
    id: Annotated[str, Field(description="The pull request id from cfg_pr_list, e.g. pr_1a2b3c4d5e6f.")],
    message: Annotated[str | None, Field(description="Message for the history entries the merge writes; defaults to the PR's message.")] = None,
    dry_run: Annotated[bool, Field(description="Run every merge check (stale, drift, validation) and return each record's change against live (state would_merge). Writes nothing.")] = False,
    no_validate: Annotated[bool, Field(description="Skip the collection validator for an emergency write (recorded in history). Off by default.")] = False,
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Merge an open pull request: write every record the head branch changed into the live database
    of the env, in one batch-atomic transaction, each recorded as a new version. Checks first that
    nothing went stale, nothing drifted and validation passes; if any check fails, or the database
    cannot guarantee atomicity (atomicity_unavailable), nothing is written. Run dry_run=true to see
    each record's change against live, and confirm with the user before merging into production."""
    return _call(
        "pr_merge", {"id": id, "message": message, "dry_run": dry_run, "no_validate": no_validate},
        config_file=config_file, env=env, author=author,
    )


@mcp.tool(**_hints('Check history integrity', read_only=True))
def cfg_fsck(
    config_file: Annotated[str | None, Field(description="Omit: the server uses the .cfg.toml it started with. A different path is refused unless the server runs with CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1.")] = None,
    env: Annotated[str, Field(description="Environment name from .cfg.toml, e.g. \"dev\" or \"prod\"; it picks the database. Defaults to dev, so pass it for any other env.")] = "dev",
    author: Annotated[str | None, Field(description="Who to record as the author, e.g. an email. Only used in open identity mode; authenticated and enforced modes record the verified identity instead and ignore or reject this.")] = None,
) -> dict[str, Any]:
    """Read-only integrity check of cfgit's own storage in this env: heads that disagree with history,
    transaction atomicity support, and any interrupted writes to reconcile. Use it when results look
    inconsistent or after a database restore; for record-level drift use cfg_status."""
    return _call("fsck", {}, config_file=config_file, env=env, author=author)


@mcp.tool(**_hints('Hash an identity token', read_only=True))
def cfg_identity_hash(
    token: Annotated[
        str,
        Field(
            description="Raw identity token string to hash into a sha256 identity;"
            f" must be at least {MIN_TOKEN_LENGTH} characters."
        ),
    ],
) -> dict[str, Any]:
    """Hash a private identity token into the sha256 value that .cfg.toml stores for token identity
    mode, plus its short fingerprint. Pure computation: reads and writes nothing. The raw token
    passes through the MCP client, so for a real secret prefer the local CLI:
    printf '%s' '<token>' | cfg identity-hash --stdin"""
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


@mcp.tool(**_hints('Check for a cfgit update', read_only=False, open_world=True))
def cfg_check_update(
    snooze_days: Annotated[
        int | None,
        Field(description="Snooze the update reminder for this many days, e.g. 30. Omit to check now."),
    ] = None,
) -> dict[str, Any]:
    """Check PyPI for a newer cfgit release. Call it at the start of a cfgit session; if
    data.update_available is true and not data.snoozed, tell the user the new version and offer to
    upgrade (pip install -U cfgit) or to snooze. NEVER upgrade for them. snooze_days (e.g. 30)
    records a local "don't ask again for N days" setting. Touches no database. Best-effort and
    fail-silent; honors CFGIT_NO_UPDATE_CHECK."""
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
    reads_only = isinstance(payload, dict) and (payload.get("dry_run") or (name == "tag" and not payload.get("name")))
    if engine is not None and name in _WRITE_ACTIONS and not reads_only:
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
