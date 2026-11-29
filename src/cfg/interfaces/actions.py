# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Shared action layer for CLI, MCP, and UI."""
from __future__ import annotations

from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, time, timedelta, timezone
import json
import re
from pathlib import Path
from typing import Any

from cfg.adapters.base import (
    AmbiguousConfig,
    AtomicityUnavailable,
    CommitOutcomeUnknown,
    NoSuchConfig,
    StaleHead,
    StaleLive,
)
from cfg.core.authz import PermissionDenied, permission_role
from cfg.core.codec import encode_extended_json
from cfg.core.config import ProjectConfig, load_config
from cfg.core.diff import format_diff
from cfg.core.hashing import _ignored_key, hash_doc
from cfg.core.engine import (
    BranchingDisabled, Engine, ListOp, RecordRef, SecretBlocked, TypeChangeBlocked, promoted_doc,
)
from cfg.core.validation import ValidationFailed
from cfg.core.identity import IdentityError, resolve_identity, resolve_self_asserted_author
from cfg.core import remedy


@dataclass(frozen=True)
class ActionContext:
    config_file: str | None = None
    env: str = "dev"
    author: str | None = None
    branch: str | None = None


EXIT_OK = 0
EXIT_ARG = 1
EXIT_DIRTY = 2
EXIT_STORAGE = 3
EXIT_FORBIDDEN = 4
EXIT_NOT_FOUND = 5
EXIT_INVARIANT = 6


def make_engine(ctx: ActionContext) -> Engine:
    project = load_config(ctx.config_file)
    return engine_for_project(project, env_name=ctx.env, author=ctx.author)


def engine_for_project(project: ProjectConfig, *, env_name: str, author: str | None) -> Engine:
    adapter = _adapter_for(project, env_name)
    env = project.envs[env_name]
    identity = resolve_identity(env, adapter, explicit_author=author)
    notifier = None
    if env.notify is not None:
        from cfg.notify import make_notifier

        notifier = make_notifier(env.notify)
    return Engine(project, adapter, env=env_name, identity=identity, notifier=notifier)


def read_engine(project: ProjectConfig, env_name: str) -> Engine:
    """An engine for reading another env (e.g. the source of `cfg promote`). It never writes,
    so it does not resolve the caller's identity for that env."""
    return Engine(project, _adapter_for(project, env_name), env=env_name, author="cfg-reader")


def _adapter_for(project: ProjectConfig, env_name: str):
    if env_name not in project.envs:
        raise ValueError(f"unknown env: {env_name} (configured: {', '.join(sorted(project.envs)) or 'none'})")
    env = project.envs[env_name]
    if env.database == "mongo":
        from cfg.adapters.mongo import MongoAdapter

        return MongoAdapter(project=project, env_name=env_name)
    if env.database == "postgres":
        from cfg.adapters.postgres import PostgresAdapter

        return PostgresAdapter(project=project, env_name=env_name)
    raise ValueError(f"unsupported database for v1 slice: {env.database}")


def envelope(fn, *args, record: str | None = None, env_name: str | None = None, **kwargs) -> dict[str, Any]:
    """`env_name`: the env the action ran against, so remedy commands name it (a promote's
    drift is in the target env, and following a remedy in the wrong env just loops)."""
    try:
        data, code = fn(*args, **kwargs)
        status = "ok" if code == EXIT_OK else "dirty" if code == EXIT_DIRTY else "error"
        env = {"status": status, "code": code, "message": "", "data": to_json(data)}
        _attach_next(env, record=record, env_name=env_name)
        return env
    except AmbiguousConfig as exc:
        return _error("bad_config", EXIT_INVARIANT, exc, record=record, env_name=env_name)
    except (StaleHead, StaleLive) as exc:
        return _error("changed_outside_cfgit", EXIT_DIRTY, exc, record=record, env_name=env_name)
    except PermissionDenied as exc:
        return _error("forbidden", EXIT_FORBIDDEN, exc, record=record, env_name=env_name)
    except IdentityError as exc:
        return _error("identity_required", EXIT_FORBIDDEN, exc, record=record, env_name=env_name)
    except AtomicityUnavailable as exc:
        return _error("atomicity_unavailable", EXIT_STORAGE, exc, record=record, env_name=env_name)
    except CommitOutcomeUnknown as exc:
        env = _error("commit_unknown", EXIT_STORAGE, exc, record=record, env_name=env_name)
        env["data"] = {"records": to_json(exc.records)}
        return env
    except NoSuchConfig as exc:
        return _error("not_found", EXIT_NOT_FOUND, exc, record=record, env_name=env_name)
    except (BranchingDisabled, SecretBlocked, ValueError, FileNotFoundError, KeyError) as exc:
        return _error("error", EXIT_ARG, exc, record=record, env_name=env_name)
    except Exception as exc:
        return _error("error", EXIT_STORAGE, exc, record=record, env_name=env_name)


def whoami(engine: Engine) -> tuple[dict[str, Any], int]:
    env = engine.config.envs[engine.env]
    return {
        "author": engine.author,
        "identity": engine.identity.history_meta(),
        "identity_display": engine.identity.display,
        "env": engine.env,
        "database": env.database,
        "permission_role": permission_role(env.permissions, engine.author),
        "permission_mode": env.permissions.mode,
        "identity_mode": env.identity.mode,
        "needs_approval": env.needs_approval,
        "open_mode_warning": remedy.OPEN_MODE_WARNING
        if remedy.open_mode_on_guarded_env(needs_approval=env.needs_approval, identity_mode=env.identity.mode)
        else None,
        "config_file": str(engine.config.path),
        "write_concern_warning": _write_concern_warning(engine),
    }, EXIT_OK


def init(engine: Engine) -> tuple[dict[str, Any], int]:
    result = engine.init()
    violations = result["invariant_violations"]
    out = plain_init(result)
    warnings = _env_warnings(engine)
    if warnings:
        out["warnings"] = warnings
    return out, EXIT_INVARIANT if violations else EXIT_OK


def status_report(engine: Engine) -> tuple[dict[str, Any], int]:
    """Situational-awareness header: which config/env/db am I on, is my identity verified, is the
    store reachable, how many records are tracked, how many drifted, and any env-shape warnings."""
    env = engine.config.envs[engine.env]
    reachable = True
    tracked = 0
    drift = 0
    try:
        rows = engine.status()
        tracked = sum(1 for r in rows if r.state != "new")
        drift = sum(1 for r in rows if r.state == "changed_outside_cfgit")
    except Exception:  # noqa: BLE001 - reachability probe, any failure means "can't reach store"
        reachable = False
    identity_meta = engine.identity.history_meta() if engine.identity else {}
    report = {
        "config_file": str(engine.config.path),
        "env": engine.env,
        "database": env.database,
        "db": env.db,
        "identity_mode": env.identity.mode,
        "authenticated": bool(identity_meta.get("authenticated")),
        "permission_mode": env.permissions.mode,
        "needs_approval": env.needs_approval,
        "reachable": reachable,
        "tracked": tracked,
        "drift": drift,
        "warnings": _env_warnings(engine),
        "nudges": _drift_nudges(tracked, drift),
    }
    return report, EXIT_OK


def _drift_nudges(tracked: int, drift: int) -> list[str]:
    """Turn a high drift ratio into an actionable suggestion. When a large share of tracked
    records drifted, every edit needs a manual adopt first and restore has no clean baseline —
    so nudge the operator to baseline the collection once with `cfg adopt --all`."""
    if drift >= 5 and tracked and drift / tracked >= 0.25:
        return [
            f"{drift}/{tracked} tracked records drifted: run `cfg adopt --all` to baseline the "
            "collection, then edits and restore work without a per-record adopt."
        ]
    return []


def _env_warnings(engine: Engine) -> list[str]:
    env = engine.config.envs[engine.env]
    warnings: list[str] = []
    if remedy.open_mode_on_guarded_env(needs_approval=env.needs_approval, identity_mode=env.identity.mode):
        warnings.append(remedy.OPEN_MODE_WARNING)
    if (write_concern := _write_concern_warning(engine)) is not None:
        warnings.append(write_concern)
    return warnings


def _write_concern_warning(engine: Engine) -> str | None:
    check = getattr(engine.adapter, "write_concern_warning", None)
    if not callable(check):
        return None
    try:
        return check()
    except Exception:  # noqa: BLE001 - a warning probe must never break the command
        return None


def status(engine: Engine, record: str | None = None) -> tuple[list[Any], int]:
    rows = engine.status(parse_record(record) if record else None)
    code = EXIT_DIRTY if any(r.state == "changed_outside_cfgit" for r in rows) else EXIT_OK
    return rows, code


def doctor(engine: Engine, record: str | None = None, *, large_field_bytes: int = 20000) -> tuple[dict[str, Any], int]:
    report = engine.doctor(
        parse_record(record) if record else None,
        large_field_bytes=large_field_bytes,
    )
    code = EXIT_OK if report.get("ok") else EXIT_DIRTY
    return report, code


def import_records(
    engine: Engine,
    record: str | None,
    *,
    all_records: bool,
    message: str,
    allow_secret: bool = False,
    dry_run: bool = False,
) -> tuple[Any, int]:
    if not all_records and not record:
        raise ValueError("import needs all_records=true or a record")
    result = engine.import_records(
        parse_record(record) if record else None,
        message=message,
        allow_secret=allow_secret,
        dry_run=dry_run,
    )
    return result, EXIT_OK


EXPORT_WARN_RECORDS = 2000
EXPORT_WARN_BYTES = 50 * 1024 * 1024  # 50 MB serialized


def export_records(engine: Engine, record: str | None = None) -> tuple[dict[str, Any], int]:
    report = engine.export_records(parse_record(record) if record else None)
    warning = _export_size_warning(report)
    if warning:
        report["warning"] = warning
    return report, EXIT_OK


def _export_size_warning(report: dict[str, Any]) -> str | None:
    """Soft warning (never a hard cap) when a snapshot is large by control-plane standards —
    it usually means the config points at a data-plane collection (events, user content, jobs),
    which cfgit is not designed to version. Triggers on record count OR serialized size."""
    count = report.get("count", 0)
    try:
        size = len(json.dumps(to_json(report)))
    except (TypeError, ValueError):
        size = 0
    reasons = []
    if count >= EXPORT_WARN_RECORDS:
        reasons.append(f"{count} records")
    if size >= EXPORT_WARN_BYTES:
        reasons.append(f"~{size // (1024 * 1024)}MB")
    if not reasons:
        return None
    return (
        f"large export ({', '.join(reasons)}). cfgit is built for control-plane collections "
        "(hundreds–low thousands of hand-curated records). If this is a data-plane collection "
        "(events, user content, jobs), it is the wrong fit; use a backup or warehouse instead."
    )


def import_from_file(
    engine: Engine,
    export_obj: Any,
    *,
    message: str,
    allow_secret: bool = False,
    allow_type_change: bool = False,
    dry_run: bool = False,
) -> tuple[dict[str, Any], int]:
    """Restore documents from a `cfg export` artifact by writing them back through the
    drift-guarded bulk-commit path (preflights the whole batch; applies none on any drift)."""
    items = _export_items_to_commit(export_obj)
    if dry_run:
        return bulk_commit_preview(engine, items, allow_type_change=allow_type_change), EXIT_OK
    result = engine.commit_many(
        items, message=message, allow_secret=allow_secret, allow_type_change=allow_type_change
    )
    return result, bulk_commit_exit_code(result)


def _export_items_to_commit(export_obj: Any) -> list[tuple[RecordRef, dict[str, Any]]]:
    if isinstance(export_obj, dict) and export_obj.get("kind") == "cfgit-export":
        rows = export_obj.get("items") or []
    elif isinstance(export_obj, list):
        rows = export_obj
    else:
        raise ValueError("import --from expects a cfg export artifact or a list of {record, doc}")
    out: list[tuple[RecordRef, dict[str, Any]]] = []
    for i, row in enumerate(rows, start=1):
        if not isinstance(row, dict) or "doc" not in row:
            raise ValueError(f"export item {i} needs a doc")
        rec = row.get("record") or (
            f"{row.get('collection')}:{row.get('record_id')}" if row.get("collection") else None
        )
        if not rec:
            raise ValueError(f"export item {i} needs record or collection+record_id")
        out.append((parse_record(rec), row["doc"]))
    return out


def diff(engine: Engine, record: str, a: str = "=HEAD", b: str = "=live") -> tuple[dict[str, Any], int]:
    changes = engine.diff(parse_record(record), a, b)
    return {"changes": changes, "text": format_diff(changes)}, EXIT_OK


def commit(
    engine: Engine,
    record: str,
    doc: dict[str, Any],
    *,
    message: str,
    allow_secret: bool = False,
    allow_type_change: bool = False,
    branch: str | None = None,
    dry_run: bool = False,
    expected_live_oid: str | None = None,
    allow_remove_fields: bool = True,
) -> tuple[dict[str, Any], int]:
    """`expected_live_oid`: the live oid the caller read before building `doc` (e.g. from
    cfg show =live); the commit refuses with stale_base if live moved since.
    `allow_remove_fields=False` (the MCP default) refuses a doc that would drop top-level
    fields live has: commit is a full replace, and a partial doc is the usual agent mistake."""
    if not allow_remove_fields:
        removed = removed_fields(engine, parse_record(record), doc)
        if removed:
            return _fields_removed([{"record": record, "fields": removed}]), EXIT_DIRTY
    on_branch = bool(branch and branch != engine.config.branches.default_branch)
    if dry_run and on_branch:
        result = engine.branch_commit(
            branch, parse_record(record), doc, message=message,
            allow_secret=allow_secret, allow_type_change=allow_type_change, dry_run=True,
        )
    elif dry_run:
        result = engine.commit_preview(
            parse_record(record), doc, allow_secret=allow_secret, allow_type_change=allow_type_change
        )
        result["impact"] = dry_run_impact(engine, record)
    elif on_branch:
        result = engine.branch_commit(
            branch, parse_record(record), doc, message=message,
            allow_secret=allow_secret, allow_type_change=allow_type_change,
        )
    else:
        result = engine.commit(
            parse_record(record), doc, message=message,
            allow_secret=allow_secret, allow_type_change=allow_type_change,
            base_live_oid=expected_live_oid,
        )
    code = EXIT_DIRTY if result.get("state") in {"changed_outside_cfgit", "stale_base"} else EXIT_OK
    return result, code


def dry_run_impact(engine: Engine, record: str) -> dict[str, Any]:
    """What a previewed write would touch: other records that mention this id and code that
    reads it (code_refs). Lets an agent see impact before writing, which `impact` (it compares
    stored refs) cannot do for a change that does not exist yet."""
    from cfg.impact.overview import code_references, references

    return {"affected_records": references(engine, record),
            "code_references": code_references(engine, record)["matches"]}


def removed_fields(engine: Engine, ref: RecordRef, doc: dict[str, Any]) -> list[str]:
    """Top-level fields live has that `doc` leaves out (so a full-replace commit would delete
    them). Fields cfgit keeps on its own are not counted: the id field, live_when, ignored
    fields, secret fields (they keep their live value) and the store's own id (`_id`)."""
    live = engine.adapter.get_record(ref.collection, ref.record_id)
    if live is None or not isinstance(doc, dict):
        return []
    coll = engine.config.collection(ref.collection)
    kept = {coll.id_field, *coll.live_when, *(path.split(".")[0] for path in coll.secret_fields)}
    storage_id = getattr(engine.adapter, "storage_id_field", None)
    if storage_id:
        kept.add(storage_id)
    return sorted(
        key for key in live
        if key not in doc and key not in kept and not _ignored_key(key, coll)
    )


def _fields_removed(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "state": "fields_removed",
        "records": records,
        "message": (
            "commit replaces the whole document, and this one leaves out fields live has, so "
            "they would be deleted. Send the full document (cfg_show ref=\"=live\", edit, commit), "
            "use cfg_set for a partial edit, or pass allow_remove_fields=true if removing them is "
            "intended."
        ),
    }


def set_fields(
    engine: Engine,
    record: str,
    assignments: list[tuple[str, Any]],
    *,
    message: str,
    allow_secret: bool = False,
    allow_type_change: bool = False,
    dry_run: bool = False,
) -> tuple[dict[str, Any], int]:
    """Fast-path scalar edit: fetch live, apply dotted assignments, route through the SAME
    commit path (drift guard + secret scan + history) — never a raw write."""
    ref = parse_record(record)
    if not assignments:
        raise ValueError("set needs at least one field=value")
    # values are decoded while building; the rest of the doc is live as stored, never re-decoded
    doc, base_live_oid = engine.build_commit_doc_with_base(ref, assignments)
    if dry_run:
        result = engine.commit_preview(
            ref, doc, allow_secret=allow_secret, allow_type_change=allow_type_change, decode=False
        )
        result["impact"] = dry_run_impact(engine, record)
        return result, EXIT_OK
    result = engine.commit(
        ref, doc, message=message, allow_secret=allow_secret, allow_type_change=allow_type_change,
        base_live_oid=base_live_oid, decode=False,
    )
    code = EXIT_DIRTY if result.get("state") in {"changed_outside_cfgit", "stale_base"} else EXIT_OK
    return result, code


def parse_assignments(pairs: list[str]) -> list[tuple[str, Any]]:
    """Parse `field=value`, `field+=value` (append to a list if absent) and `field-=value`
    (remove every equal element) tokens. Values are JSON-coerced (true/5/["a"] type
    naturally); a `str:` prefix forces a string literal (e.g. version=str:1.0, ids-=str:5)."""
    out: list[tuple[str, Any]] = []
    for pair in pairs:
        if "=" not in pair:
            raise ValueError(f"expected field=value, got {pair!r}")
        field, raw = pair.split("=", 1)
        out.append(_assignment(field, _coerce_value(raw), pair))
    return out


def _assignment(field: str, value: Any, source: Any) -> tuple[str, Any]:
    field = field.strip()
    op = None
    if field.endswith("+"):
        field, op = field[:-1].rstrip(), "append"
    elif field.endswith("-"):
        field, op = field[:-1].rstrip(), "remove"
    if not field:
        raise ValueError(f"empty field name in {source!r}")
    return (field, ListOp(op, value)) if op else (field, value)


def _coerce_value(raw: str) -> Any:
    if raw.startswith("str:"):
        return raw[4:]
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return raw


_ASSIGNMENT_KEY = re.compile(r"(?:^|\s)([A-Za-z_][\w.\-]*(?:\+=|-=|=))")


def _split_assignment_string(text: str) -> list[str]:
    """`"retry.max=5 tools+=[\"a\",\"b\"] note=two words"` -> one `field=value` token per key.
    A value runs to the next ` key=` (so it may hold spaces and JSON as written); it is never
    shell-unquoted, which used to turn `["a","b"]` into the string `[a,b]`."""
    starts = list(_ASSIGNMENT_KEY.finditer(text))
    if not starts or text[: starts[0].start()].strip():
        raise ValueError(
            'assignments must be an object ({"retry.max": 5}), a list of {field, value, op}, '
            'or "field=value" pairs separated by spaces'
        )
    tokens = []
    for i, match in enumerate(starts):
        end = starts[i + 1].start() if i + 1 < len(starts) else len(text)
        tokens.append(text[match.start(1):end].strip())
    return tokens


def _assignments_from_payload(value: Any) -> list[tuple[str, Any]]:
    """Accept assignments as a dict {path: typed_value} (MCP), a list of `field=value` strings
    (CLI), or a JSON string of either."""
    if value is None:
        raise ValueError("set needs assignments")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return parse_assignments(_split_assignment_string(value))
    if isinstance(value, dict):
        # {"orgs+=": "abc"} / {"orgs-=": "abc"} are list edits, like the CLI tokens
        out: list[tuple[str, Any]] = []
        for key, val in value.items():
            key = str(key)
            if key.endswith(("+=", "-=")):
                out.append(_assignment(key[:-1], val, key))
            else:
                out.append((key, val))
        return out
    if isinstance(value, list):
        if all(isinstance(item, str) for item in value):
            return parse_assignments(value)
        # list of {field, value, op?} objects; op is "set" (default), "append" or "remove"
        out = []
        for item in value:
            if not isinstance(item, dict) or "field" not in item:
                raise ValueError("each assignment needs a 'field' (and 'value')")
            op = str(item.get("op") or "set")
            if op not in {"set", "append", "remove"}:
                raise ValueError(f"assignment op must be set, append or remove, got {op!r}")
            field_name, val = str(item["field"]), item.get("value")
            out.append((field_name, ListOp(op, val)) if op != "set" else (field_name, val))
        return out
    raise ValueError("assignments must be a mapping, a list, or a JSON string")


def bulk_commit(
    engine: Engine,
    items: Any,
    *,
    message: str,
    allow_secret: bool = False,
    allow_type_change: bool = False,
    branch: str | None = None,
    dry_run: bool = False,
    allow_remove_fields: bool = True,
) -> tuple[dict[str, Any], int]:
    parsed = _bulk_commit_items(items)
    if not allow_remove_fields:
        offenders = [
            {"record": f"{ref.collection}:{ref.record_id}", "fields": fields}
            for ref, doc in parsed
            if (fields := removed_fields(engine, ref, doc))
        ]
        if offenders:
            return _fields_removed(offenders), EXIT_DIRTY
    if dry_run:
        if branch and branch != engine.config.branches.default_branch:
            result = engine.branch_commit_many(branch, parsed, message=message, allow_secret=allow_secret,
                                               allow_type_change=allow_type_change, dry_run=True)
            return result, bulk_commit_exit_code(result)
        return bulk_commit_preview(engine, parsed, allow_type_change=allow_type_change), EXIT_OK
    if branch and branch != engine.config.branches.default_branch:
        result = engine.branch_commit_many(
            branch, parsed, message=message, allow_secret=allow_secret, allow_type_change=allow_type_change
        )
    else:
        result = engine.commit_many(
            parsed, message=message, allow_secret=allow_secret, allow_type_change=allow_type_change
        )
    return result, bulk_commit_exit_code(result)


def bulk_commit_preview(
    engine: Engine,
    items: list[tuple[RecordRef, dict[str, Any]]],
    *,
    allow_type_change: bool = False,
) -> dict[str, Any]:
    """Dry-run a bulk commit: preview each record without writing. Aggregates per-record
    would_commit / noop / changed_outside_cfgit so the operator sees the whole blast radius of a
    collection-scale replace before applying it. Mirrors commit_many's per-record semantics."""
    results: list[dict[str, Any]] = []
    would_change = drift = noop = type_blocked = invalid = 0
    for ref, doc in items:
        try:
            preview = engine.commit_preview(ref, doc, allow_type_change=allow_type_change)
        except NoSuchConfig:
            results.append({"record": f"{ref.collection}:{ref.record_id}", "state": "missing"})
            continue
        except TypeChangeBlocked as exc:
            # report every affected row instead of stopping at the first one
            type_blocked += 1
            results.append({
                "record": f"{ref.collection}:{ref.record_id}",
                "state": "type_change_blocked",
                "type_changes": exc.type_changes,
            })
            continue
        except ValidationFailed as exc:
            invalid += 1
            results.append({
                "record": f"{ref.collection}:{ref.record_id}",
                "state": "validation_failed",
                "problems": exc.problems,
            })
            continue
        state = preview.get("state")
        if state == "would_commit":
            would_change += 1
        elif state == "changed_outside_cfgit":
            drift += 1
        elif state == "noop":
            noop += 1
        results.append({"record": f"{ref.collection}:{ref.record_id}", **preview})
    return {
        "state": "dry_run",
        "summary": {
            "total": len(items),
            "would_commit": would_change,
            "drift": drift,
            "noop": noop,
            "type_change_blocked": type_blocked,
            "validation_failed": invalid,
        },
        "results": results,
    }


def log(
    engine: Engine, record: str, *, limit: int | None = 20, since: str | None = None
) -> tuple[list[dict[str, Any]], int]:
    since_dt = _parse_since(since) if since else None
    return engine.log(parse_record(record), limit=limit, since=since_dt), EXIT_OK


_TIME_FORMS = "an ISO date (2026-11-28), an ISO date-time (2026-11-28T09:30:00Z), or a relative 7d / 12h / 30m"


def _relative(value: str) -> datetime | None:
    units = {"d": timedelta(days=1), "h": timedelta(hours=1), "m": timedelta(minutes=1)}
    if value[:-1].isdigit() and value[-1:] in units:
        return datetime.now(timezone.utc) - int(value[:-1]) * units[value[-1]]
    return None


def _parse_since(raw: str) -> datetime:
    """`--since` takes an ISO date/datetime (start of day for a bare date) or a relative
    `<n>d` / `<n>h` / `<n>m`."""
    value = raw.strip()
    if (ago := _relative(value)) is not None:
        return ago
    try:
        if len(value) == 10:
            return datetime.combine(datetime.fromisoformat(value).date(), time.min, tzinfo=timezone.utc)
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"since={raw!r} is not a time: use {_TIME_FORMS}") from None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def recent_history(engine: Engine, *, limit: int | None = 50) -> tuple[list[dict[str, Any]], int]:
    return engine.recent_history(limit=limit), EXIT_OK


def show(engine: Engine, record: str, ref: str) -> tuple[dict[str, Any], int]:
    """The version at `ref`. `doc` is Extended JSON ({"$date": ...}, {"$numberDecimal": ...},
    {"$oid": ...}), the form commit/set/add accept, so show -> edit -> commit round-trips
    without changing a stored type."""
    version = dict(engine.resolve_ref(parse_record(record), ref))
    if isinstance(version.get("doc"), dict):
        version["doc"] = encode_extended_json(version["doc"])
    return version, EXIT_OK


def adopt(
    engine: Engine,
    record: str | None,
    *,
    all_records: bool,
    message: str,
    allow_secret: bool = False,
    dry_run: bool = False,
) -> tuple[Any, int]:
    if dry_run:
        return _adopt_preview(engine, record, all_records=all_records), EXIT_OK
    if all_records:
        results = []
        for row in engine.status():
            if row.state == "changed_outside_cfgit":
                result = engine.adopt(
                    RecordRef(row.collection, row.record_id),
                    message=message,
                    allow_secret=allow_secret,
                )
                results.append({"collection": row.collection, "record_id": row.record_id, **result})
        return results, EXIT_OK
    if not record:
        raise ValueError("adopt needs all_records=true or a record")
    return engine.adopt(parse_record(record), message=message, allow_secret=allow_secret), EXIT_OK


def _adopt_preview(engine: Engine, record: str | None, *, all_records: bool) -> list[dict[str, Any]]:
    """What adopt would record: each drifted record's change from HEAD to live. Writes nothing."""
    if not all_records and not record:
        raise ValueError("adopt needs all_records=true or a record")
    refs = [parse_record(record)] if record else None
    rows = engine.status() if refs is None else engine.status(refs[0])
    out: list[dict[str, Any]] = []
    for row in rows:
        ref = RecordRef(row.collection, row.record_id)
        if row.state != "changed_outside_cfgit":
            out.append({"collection": row.collection, "record_id": row.record_id, "state": row.state})
            continue
        out.append({"collection": row.collection, "record_id": row.record_id, "state": "would_adopt",
                    "changes": engine.diff(ref, "=HEAD", "=live")})
    return out


def restore(
    engine: Engine,
    *,
    record: str | None = None,
    ref: str | None = None,
    as_of: str | None = None,
    tag: str | None = None,
    dry_run: bool = False,
    message: str,
    discard_drift: bool = False,
) -> tuple[dict[str, Any], int]:
    if as_of and tag:
        raise ValueError("restore accepts only one of as_of or tag")
    if discard_drift and (as_of or tag):
        raise ValueError("discard_drift applies to a single-record restore (record + ref)")
    if as_of:
        if record or ref:
            raise ValueError("restore as_of restores all records; omit record and ref")
        result = engine.restore_system_as_of(parse_when(as_of), message=message, dry_run=dry_run)
        code = restore_exit_code(result)
        return result, code
    if tag:
        if record or ref:
            raise ValueError("restore tag restores all records; omit record and ref")
        result = engine.restore_system_tag(tag, message=message, dry_run=dry_run)
        code = restore_exit_code(result)
        return result, code
    if not record or not ref:
        raise ValueError("restore needs record and ref, or as_of/tag")
    result = engine.restore(parse_record(record), ref, message=message, dry_run=dry_run, discard_drift=discard_drift)
    if dry_run:
        return result, restore_exit_code(result)
    code = EXIT_DIRTY if result.get("state") == "changed_outside_cfgit" else EXIT_OK
    return result, code


def tag(engine: Engine, name: str | None, *, force: bool = False) -> tuple[list[dict[str, Any]], int]:
    # no name lists the existing tags (read-only); a name labels every record's current version
    if name is None:
        return engine.tag_list(), EXIT_OK
    return engine.tag(name, force=force), EXIT_OK


def branch_list(engine: Engine) -> tuple[list[dict[str, Any]], int]:
    return engine.branch_list(), EXIT_OK


def branch_create(
    engine: Engine,
    name: str,
    *,
    from_branch: str = "main",
    message: str | None = None,
) -> tuple[dict[str, Any], int]:
    return engine.branch_create(name, from_branch=from_branch, message=message), EXIT_OK


def branch_delete(engine: Engine, name: str, *, dry_run: bool = False) -> tuple[dict[str, Any], int]:
    return engine.branch_delete(name, dry_run=dry_run), EXIT_OK


def branch_diff(engine: Engine, range_expr: str) -> tuple[dict[str, Any], int]:
    return engine.branch_diff(range_expr), EXIT_OK


def branch_log(engine: Engine, branch: str, *, limit: int | None = 20) -> tuple[list[dict[str, Any]], int]:
    return engine.branch_log(branch, limit=limit), EXIT_OK


def pr_create(engine: Engine, *, base: str, head: str, message: str) -> tuple[dict[str, Any], int]:
    return engine.pr_create(base=base, head=head, message=message), EXIT_OK


def pr_list(engine: Engine, *, status: str | None = None) -> tuple[list[dict[str, Any]], int]:
    return engine.pr_list(status=status), EXIT_OK


def pr_show(engine: Engine, pr_id: str) -> tuple[dict[str, Any], int]:
    return engine.pr_show(pr_id), EXIT_OK


def pr_close(engine: Engine, pr_id: str) -> tuple[dict[str, Any], int]:
    return engine.pr_close(pr_id), EXIT_OK


def pr_merge(engine: Engine, pr_id: str, *, message: str | None = None, dry_run: bool = False) -> tuple[dict[str, Any], int]:
    result = engine.pr_merge(pr_id, message=message, dry_run=dry_run)
    if result.get("state") == "changed_outside_cfgit":
        result["hint"] = (
            "main has drift on this record. Discarding it (restore =HEAD --discard-drift) keeps this PR "
            "mergeable; adopting it moves main, which makes the PR stale, so the change then has to be "
            "re-committed on the branch from the adopted version and opened as a new PR."
        )
    # anything but a merge (stale, changed_outside_cfgit, ...) is a refusal: runtime unchanged
    return result, EXIT_OK if result.get("state") in {"merged", "would_merge"} else EXIT_DIRTY


def fsck(engine: Engine) -> tuple[dict[str, Any], int]:
    return {
        "invariant_violations": engine.adapter.check_runtime_invariant(),
        "atomicity": engine.adapter.check_atomicity_scope(),
        "reconcile": engine.adapter.reconcile(),
    }, EXIT_OK


def add(
    engine: Engine,
    record: str,
    doc: dict[str, Any],
    *,
    message: str,
    allow_secret: bool = False,
    dry_run: bool = False,
) -> tuple[dict[str, Any], int]:
    return engine.add(parse_record(record), doc, message=message, allow_secret=allow_secret, dry_run=dry_run), EXIT_OK


def rm(
    engine: Engine,
    record: str,
    *,
    message: str,
    dry_run: bool = False,
    force: bool = False,
) -> tuple[dict[str, Any], int]:
    """Delete a record with a tombstone in history. Runs the impact reference scan first and
    refuses if other records (or code, per `code_refs`) mention this id, unless `force`."""
    from cfg.impact.overview import code_references, references

    ref = parse_record(record)
    if engine.adapter.get_record(ref.collection, ref.record_id) is None:
        raise NoSuchConfig(record)
    code = code_references(engine, record)
    records = references(engine, record)
    impact_info: dict[str, Any] = {"available": True, "affected_records": records,
                                   "code_references": code["matches"]}
    referenced = bool(records or code["matches"])
    if referenced and not force:
        # a dry run reports the block as its state too: agents branch on `state`
        return {
            "state": "blocked_by_references",
            "record": record,
            "dry_run": dry_run,
            "impact": impact_info,
            "hint": "other records or code (code_refs) mention this id; update them first, or rerun with --force",
        }, EXIT_DIRTY
    result = engine.rm(ref, message=message, dry_run=dry_run)
    result["impact"] = impact_info
    if referenced:
        result["forced"] = True
    code = EXIT_DIRTY if result.get("state") == "changed_outside_cfgit" else EXIT_OK
    return result, code


def promote(
    engine: Engine,
    record: str | None,
    *,
    from_env: str,
    ref: str = "=live",
    tag: str | None = None,
    message: str,
    allow_secret: bool = False,
    allow_type_change: bool = False,
    dry_run: bool = False,
    source: Engine | None = None,
) -> tuple[dict[str, Any], int]:
    """Copy a record's version from `from_env` into this engine's env (the target), through the
    target's normal commit/add path: its identity, permissions, validation, type guard and drift
    guard all apply. `promote_ignore` / ignored / secret paths keep the target's values.
    With `tag`, promotes every record tagged in the source (preflighted: any refusal stops the
    batch before the first write)."""
    if from_env == engine.env:
        raise ValueError("promote needs different --from and --to envs")
    engine._authorize("promote")  # so admin_actions = ["promote"] can restrict it
    src = source or read_engine(engine.config, from_env)
    if tag:
        if record:
            raise ValueError("promote takes a record or --tag, not both")
        return _promote_tag(engine, src, tag=tag, message=message, allow_secret=allow_secret,
                            allow_type_change=allow_type_change, dry_run=dry_run)
    if not record:
        raise ValueError("promote needs a record or --tag")
    result = _promote_one(engine, src, parse_record(record), ref=ref, message=message,
                          allow_secret=allow_secret, allow_type_change=allow_type_change, dry_run=dry_run)
    code = EXIT_DIRTY if result.get("state") in {"changed_outside_cfgit", "stale_base", "source_drifted"} else EXIT_OK
    return result, code


def _promote_one(
    target: Engine,
    src: Engine,
    record: RecordRef,
    *,
    ref: str,
    message: str,
    allow_secret: bool,
    allow_type_change: bool,
    dry_run: bool,
) -> dict[str, Any]:
    source = src.resolve_ref(record, ref)
    if source.get("op") == "delete":
        return {"collection": record.collection, "record_id": record.record_id, "state": "deleted_in_source",
                "from": {"env": src.env, "seq": source.get("seq")}}
    if ref.lstrip("=") == "live":
        # a tracked source whose live doc drifted from its recorded head: promoting it would
        # ship an out-of-band edit to the target unreviewed
        head = src.adapter.get_head(record.collection, record.record_id)
        if head is not None and head.get("op") != "delete" and head.get("oid") != source.get("oid"):
            return {"collection": record.collection, "record_id": record.record_id, "state": "source_drifted",
                    "from": {"env": src.env, "live_oid": source.get("oid"), "head_oid": head.get("oid")}}
    coll = target.config.collection(record.collection)
    target_live = target.adapter.get_record(record.collection, record.record_id)
    doc = promoted_doc(source["doc"], target_live, coll,
                       storage_id_field=getattr(target.adapter, "storage_id_field", None))
    provenance = {"env": src.env, "ref": ref, "seq": source.get("seq"), "oid": source.get("oid")}
    label = f"{record.collection}:{record.record_id}"
    if target_live is None:
        result = target.add(record, doc, message=message, allow_secret=allow_secret, dry_run=dry_run,
                            extra_meta={"promoted_from": provenance})
    elif dry_run:
        result = target.commit_preview(record, doc, allow_secret=allow_secret, allow_type_change=allow_type_change)
    else:
        result = target.commit(record, doc, message=message, allow_secret=allow_secret,
                               allow_type_change=allow_type_change, extra_meta={"promoted_from": provenance},
                               base_live_oid=hash_doc(target_live, coll))
    impact_info: dict[str, Any] = {"available": True, **dry_run_impact(target, label)}
    return {"collection": record.collection, "record_id": record.record_id, **result,
            "from": provenance, "to": target.env, "impact": impact_info}


def _promote_tag(
    target: Engine,
    src: Engine,
    *,
    tag: str,
    message: str,
    allow_secret: bool,
    allow_type_change: bool,
    dry_run: bool,
) -> tuple[dict[str, Any], int]:
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in src.adapter.query_history(tag=tag, limit=None, order="desc", with_doc=False):
        key = (row["collection"], row["record_id"])
        if key not in latest or int(row["seq"]) > int(latest[key]["seq"]):
            latest[key] = row
    if not latest:
        raise NoSuchConfig(f"tag not found in {src.env}: {tag}")
    items = [(RecordRef(c, r), f"@{row['seq']}") for (c, r), row in sorted(latest.items())]
    opts = {"message": message, "allow_secret": allow_secret, "allow_type_change": allow_type_change}
    # preflight every record before writing any
    previews: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    for record, ref in items:
        try:
            preview = _promote_one(target, src, record, ref=ref, dry_run=True, **opts)
        except Exception as exc:
            blocked.append({"collection": record.collection, "record_id": record.record_id, "state": "failed",
                            "error": str(exc), "error_type": exc.__class__.__name__})
            continue
        if preview.get("state") == "changed_outside_cfgit":
            blocked.append(preview)
        previews.append(preview)
    if blocked:
        return {"state": "blocked", "tag": tag, "failed": blocked, "results": []}, EXIT_DIRTY
    if dry_run:
        return {"state": "dry_run", "tag": tag, "results": previews}, EXIT_OK
    results: list[dict[str, Any]] = []
    for offset, (record, ref) in enumerate(items):
        try:
            result = _promote_one(target, src, record, ref=ref, dry_run=False, **opts)
        except Exception as exc:
            result = {"collection": record.collection, "record_id": record.record_id, "state": "failed",
                      "error": str(exc), "error_type": exc.__class__.__name__}
        if result.get("state") not in {"committed", "added", "noop", "deleted_in_source"}:
            # drifted or raced since the preflight: stop, and say exactly what landed
            pending = [f"{r.collection}:{r.record_id}" for r, _ in items[offset + 1:]]
            return {"state": "partial", "tag": tag, "results": results, "failed": [result], "pending": pending}, EXIT_STORAGE
        results.append(result)
    return {"state": "promoted", "tag": tag, "results": results}, EXIT_OK


def impact(
    engine: Engine,
    record: str,
    *,
    a: str = "=HEAD",
    b: str = "=live",
    use_llm: bool = False,
    provider: str | None = None,
    model: str | None = None,
    against: list[str] | None = None,
    proposed: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], int]:
    """With `proposed` (a document not written yet) the report compares live to it, so the
    impact of a change can be read before making it; `a` then defaults to =live."""
    from cfg.impact.overview import format_impact, overview

    if proposed is not None and a == "=HEAD":
        a = "=live"
    data = overview(engine, record, a=a, b=b, use_llm=use_llm, provider=provider, model=model, against=against,
                    proposed=proposed)
    data["text"] = format_impact(data)
    return data, EXIT_OK


def run_named_action(name: str, engine: Engine, payload: dict[str, Any] | None = None) -> tuple[Any, int]:
    payload = payload or {}
    engine.skip_validation = bool(payload.get("no_validate"))
    if name == "whoami":
        return whoami(engine)
    if name == "init":
        return init(engine)
    if name == "status":
        return status(engine, _blank_to_none(payload.get("record")))
    if name == "doctor":
        return doctor(
            engine,
            _blank_to_none(payload.get("record")),
            large_field_bytes=int(payload.get("large_field_bytes") or 20000),
        )
    if name == "import":
        if payload.get("export") is not None or payload.get("from") is not None:
            return import_from_file(
                engine,
                payload.get("export") if payload.get("export") is not None else payload.get("from"),
                message=str(payload.get("message") or "import from export file"),
                allow_secret=bool(payload.get("allow_secret")),
                allow_type_change=bool(payload.get("allow_type_change")),
                dry_run=bool(payload.get("dry_run")),
            )
        return import_records(
            engine,
            _blank_to_none(payload.get("record")),
            all_records=bool(payload.get("all_records") or payload.get("all")),
            message=str(payload.get("message") or "initial import"),
            allow_secret=bool(payload.get("allow_secret")),
            dry_run=bool(payload.get("dry_run")),
        )
    if name == "export":
        return export_records(engine, _blank_to_none(payload.get("record")))
    if name == "diff":
        return diff(
            engine,
            _required(payload, "record"),
            str(payload.get("a") or "=HEAD"),
            str(payload.get("b") or "=live"),
        )
    if name == "commit":
        if payload.get("items") is not None:
            return bulk_commit(
                engine,
                payload.get("items"),
                message=str(payload.get("message") or "commit"),
                allow_secret=bool(payload.get("allow_secret")),
                allow_type_change=bool(payload.get("allow_type_change")),
                branch=_blank_to_none(payload.get("branch")),
                dry_run=bool(payload.get("dry_run")),
                allow_remove_fields=bool(payload.get("allow_remove_fields", True)),
            )
        return commit(
            engine,
            _required(payload, "record"),
            _doc(payload.get("doc")),
            expected_live_oid=_blank_to_none(payload.get("expected_live_oid")),
            message=str(payload.get("message") or "commit"),
            allow_secret=bool(payload.get("allow_secret")),
            allow_type_change=bool(payload.get("allow_type_change")),
            branch=_blank_to_none(payload.get("branch")),
            dry_run=bool(payload.get("dry_run")),
            allow_remove_fields=bool(payload.get("allow_remove_fields", True)),
        )
    if name == "set":
        return set_fields(
            engine,
            _required(payload, "record"),
            _assignments_from_payload(payload.get("assignments")),
            message=str(payload.get("message") or "set fields"),
            allow_secret=bool(payload.get("allow_secret")),
            allow_type_change=bool(payload.get("allow_type_change")),
            dry_run=bool(payload.get("dry_run")),
        )
    if name in {"bulk_commit", "commit_many"}:
        return bulk_commit(
            engine,
            payload.get("items"),
            message=str(payload.get("message") or "bulk commit"),
            allow_secret=bool(payload.get("allow_secret")),
            allow_type_change=bool(payload.get("allow_type_change")),
            branch=_blank_to_none(payload.get("branch")),
            dry_run=bool(payload.get("dry_run")),
            allow_remove_fields=bool(payload.get("allow_remove_fields", True)),
        )
    if name == "add":
        return add(
            engine,
            _required(payload, "record"),
            _doc(payload.get("doc")),
            message=str(payload.get("message") or ""),
            allow_secret=bool(payload.get("allow_secret")),
            dry_run=bool(payload.get("dry_run")),
        )
    if name == "rm":
        return rm(
            engine,
            _required(payload, "record"),
            message=str(payload.get("message") or ""),
            dry_run=bool(payload.get("dry_run")),
            force=bool(payload.get("force")),
        )
    if name == "promote":
        return promote(
            engine,
            _blank_to_none(payload.get("record")),
            from_env=_required(payload, "from_env"),
            ref=str(payload.get("ref") or "=live"),
            tag=_blank_to_none(payload.get("tag")),
            message=str(payload.get("message") or ""),
            allow_secret=bool(payload.get("allow_secret")),
            allow_type_change=bool(payload.get("allow_type_change")),
            dry_run=bool(payload.get("dry_run")),
        )
    if name == "log":
        return log(
            engine,
            _required(payload, "record"),
            limit=int(payload.get("limit") or 20),
            since=_blank_to_none(payload.get("since")),
        )
    if name == "recent_history":
        return recent_history(engine, limit=int(payload.get("limit") or 50))
    if name == "show":
        return show(engine, _required(payload, "record"), str(payload.get("ref") or "HEAD"))
    if name == "adopt":
        return adopt(
            engine,
            _blank_to_none(payload.get("record")),
            all_records=bool(payload.get("all_records") or payload.get("all")),
            message=str(payload.get("message") or "adopt drift"),
            allow_secret=bool(payload.get("allow_secret")),
            dry_run=bool(payload.get("dry_run")),
        )
    if name == "restore":
        return restore(
            engine,
            record=_blank_to_none(payload.get("record")),
            ref=_blank_to_none(payload.get("ref")),
            as_of=_blank_to_none(payload.get("as_of")),
            tag=_blank_to_none(payload.get("tag")),
            dry_run=bool(payload.get("dry_run")),
            message=str(payload.get("message") or "restore"),
            discard_drift=bool(payload.get("discard_drift")),
        )
    if name == "tag":
        return tag(engine, _blank_to_none(payload.get("name")), force=bool(payload.get("force")))
    if name == "branch_list":
        return branch_list(engine)
    if name == "branch_create":
        return branch_create(
            engine,
            _required(payload, "name"),
            from_branch=str(payload.get("from_branch") or payload.get("from") or "main"),
            message=_blank_to_none(payload.get("message")),
        )
    if name == "branch_delete":
        return branch_delete(engine, _required(payload, "name"), dry_run=bool(payload.get("dry_run")))
    if name == "branch_diff":
        return branch_diff(engine, _required(payload, "range"))
    if name == "branch_log":
        return branch_log(engine, _required(payload, "branch"), limit=int(payload.get("limit") or 20))
    if name == "pr_create":
        return pr_create(
            engine,
            base=str(payload.get("base") or "main"),
            head=_required(payload, "head"),
            message=str(payload.get("message") or "open PR"),
        )
    if name == "pr_list":
        return pr_list(engine, status=_blank_to_none(payload.get("status")))
    if name == "pr_show":
        return pr_show(engine, _required(payload, "id"))
    if name == "pr_close":
        return pr_close(engine, _required(payload, "id"))
    if name == "pr_merge":
        return pr_merge(engine, _required(payload, "id"), message=_blank_to_none(payload.get("message")),
                        dry_run=bool(payload.get("dry_run")))
    if name == "fsck":
        return fsck(engine)
    if name == "impact":
        return impact(
            engine,
            _required(payload, "record"),
            a=str(payload.get("a") or "=HEAD"),
            b=str(payload.get("b") or "=live"),
            use_llm=bool(payload.get("use_llm") or payload.get("llm")),
            provider=_blank_to_none(payload.get("provider")),
            model=_blank_to_none(payload.get("model")),
            against=_as_record_list(payload.get("against")),
            proposed=_doc(payload["doc"]) if payload.get("doc") is not None else None,
        )
    raise ValueError(f"unknown action: {name}")


def _as_record_list(value: Any) -> list[str] | None:
    """Parse an `against` selection from a list (MCP/JSON) or a comma/space string (form)."""
    if value is None:
        return None
    if isinstance(value, str):
        items = [part.strip() for part in value.replace("\n", ",").replace(" ", ",").split(",")]
    elif isinstance(value, (list, tuple)):
        items = [
            part.strip()
            for raw in value
            for part in str(raw).replace("\n", ",").replace(" ", ",").split(",")
        ]
    else:
        return None
    items = [part for part in items if part]
    return items or None


def parse_record(raw: str | None) -> RecordRef:
    if not raw or ":" not in raw:
        raise ValueError("record must be collection:id, for example agent_configs:agent_planner")
    collection, record_id = raw.split(":", 1)
    if not collection or not record_id:
        raise ValueError("record must be collection:id")
    return RecordRef(collection, record_id)


def parse_when(raw: str) -> datetime:
    """A point in time for `restore --as-of`: an ISO date (its end of day), an ISO date-time,
    or a relative `7d` / `12h` / `30m` ago."""
    value = raw.strip()
    if (ago := _relative(value)) is not None:
        return ago
    date_only = len(value) == 10 and value[4] == "-" and value[7] == "-"
    try:
        if date_only:
            dt = datetime.combine(datetime.fromisoformat(value).date(), time.max)
        else:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"as_of={raw!r} is not a time: use {_TIME_FORMS}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def load_json_file(path: str) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("--from file must contain one JSON object")
    return data


def parse_json_doc(value: str | dict[str, Any]) -> dict[str, Any]:
    return _doc(value)


def parse_bulk_commit_items(value: Any) -> list[tuple[RecordRef, dict[str, Any]]]:
    return _bulk_commit_items(value)


def to_json(value: Any) -> Any:
    if is_dataclass(value):
        return to_json(asdict(value))
    if isinstance(value, dict):
        return {str(k): to_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_json(v) for v in value]
    if isinstance(value, datetime):
        # stores hand back naive UTC (Mongo) and aware datetimes; always print the offset
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()
    try:
        json.dumps(value)
        return value
    except TypeError:
        return str(value)


def plain_init(result: dict[str, Any]) -> dict[str, Any]:
    atomic = result["atomic"]
    return {
        "atomic": asdict(atomic) if is_dataclass(atomic) else atomic,
        "invariant_violations": result["invariant_violations"],
        "branches": result.get("branches"),
    }


def restore_exit_code(result: dict[str, Any]) -> int:
    if result.get("state") in {"blocked", "changed_outside_cfgit"}:
        return EXIT_DIRTY
    if result.get("state") == "partial":
        return EXIT_STORAGE
    return EXIT_OK


def bulk_commit_exit_code(result: dict[str, Any]) -> int:
    if result.get("state") == "blocked":
        return EXIT_DIRTY
    if result.get("state") == "partial":
        return EXIT_STORAGE
    return EXIT_OK


def resolve_author(explicit: str | None = None) -> str:
    return resolve_self_asserted_author(explicit)


def _bulk_commit_items(value: Any) -> list[tuple[RecordRef, dict[str, Any]]]:
    if value is None:
        raise ValueError("bulk commit needs items")
    if isinstance(value, str):
        return _bulk_commit_items(json.loads(value))
    if isinstance(value, dict):
        if "items" in value:
            return _bulk_commit_items(value["items"])
        return [(parse_record(record), _doc(doc)) for record, doc in value.items()]
    if not isinstance(value, list):
        raise ValueError("bulk commit items must be a list, mapping, or JSON string")

    out: list[tuple[RecordRef, dict[str, Any]]] = []
    for index, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"bulk commit item {index} must be an object")
        record = _blank_to_none(item.get("record"))
        if record is None:
            collection = _blank_to_none(item.get("collection"))
            record_id = _blank_to_none(item.get("record_id") or item.get("id"))
            if not collection or not record_id:
                raise ValueError(f"bulk commit item {index} needs record or collection+record_id")
            record = f"{collection}:{record_id}"
        if "doc" not in item:
            raise ValueError(f"bulk commit item {index} needs doc")
        out.append((parse_record(record), _doc(item.get("doc"))))
    return out


def _doc(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            data = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"doc_json is not valid JSON ({exc})") from None
        if isinstance(data, dict):
            return data
    raise ValueError("doc must be a JSON object")


def _required(payload: dict[str, Any], key: str) -> str:
    value = _blank_to_none(payload.get(key))
    if value is None:
        raise ValueError(f"{key} is required")
    return value


def _blank_to_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# refusals raised as exceptions still get a machine-readable `state` agents can branch on
_ERROR_STATES = {
    "TypeChangeBlocked": "type_change_blocked",
    "ValidationFailed": "validation_failed",
    "SecretBlocked": "secret_blocked",
    "NoSuchConfig": "not_found",
    "PermissionDenied": "forbidden",
    "IdentityError": "identity_required",
    "StaleHead": "changed_outside_cfgit",
    "StaleLive": "changed_outside_cfgit",
    "CommitOutcomeUnknown": "commit_unknown",
    "AtomicityUnavailable": "atomicity_unavailable",
}


def _error(status: str, code: int, exc: Exception, *, record: str | None = None,
           env_name: str | None = None) -> dict[str, Any]:
    # KeyError's str() is its repr ("'unknown collection: x'"); show the plain message
    text = str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc)
    env = {"status": status, "code": code, "message": text, "data": None}
    nxt = remedy.next_for(
        status=status,
        code=code,
        error_class=exc.__class__.__name__,
        record=record,
        message=text,
        env=env_name,
    )
    env["state"] = _ERROR_STATES.get(exc.__class__.__name__)
    env["next"] = nxt.to_json() if nxt else None
    return env


def _attach_next(env: dict[str, Any], *, record: str | None, env_name: str | None = None) -> None:
    """Additively attach a top-level `state` echo and a `next` remedy to a success/dirty
    envelope. Both may be None. The record for `{record}` substitution is taken from the
    result payload when present, else the caller's hint."""
    data = env.get("data")
    state = None
    payload_record = record
    if isinstance(data, dict):
        state = data.get("state")
        payload_record = _record_from(data) or record
    elif isinstance(data, list):
        # batch results (adopt --all, bulk): surface the first actionable state, if any
        for item in data:
            if isinstance(item, dict) and item.get("state") in _ACTIONABLE_LIST_STATES:
                state = item.get("state")
                payload_record = _record_from(item) or record
                break
    env["state"] = state
    source = data.get("from") if isinstance(data, dict) and isinstance(data.get("from"), dict) else {}
    nxt = remedy.next_for(status=env.get("status"), code=env.get("code"), state=state, record=payload_record,
                          env=env_name, from_env=source.get("env"))
    env["next"] = nxt.to_json() if nxt else None


_ACTIONABLE_LIST_STATES = {"changed_outside_cfgit", "missing", "failed", "blocked"}


def _record_from(item: dict[str, Any]) -> str | None:
    coll = item.get("collection")
    rid = item.get("record_id")
    if coll and rid:
        return f"{coll}:{rid}"
    return None
