# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""cfg CLI."""
from __future__ import annotations

import argparse
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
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
from cfg.core.hashing import hash_doc
from cfg.core.engine import BranchingDisabled, Engine, RecordRef, SecretBlocked
from cfg.core.identity import IdentityError, hash_token, resolve_identity
from cfg.core import remedy


EXIT_OK = 0
EXIT_ARG = 1
EXIT_DIRTY = 2
EXIT_STORAGE = 3
EXIT_FORBIDDEN = 4
EXIT_NOT_FOUND = 5
EXIT_INVARIANT = 6


def main(argv: list[str] | None = None) -> int:
    _load_dotenv(Path(".env"))
    parser = _parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    json_mode = "--json" in raw_argv
    raw_argv = [item for item in raw_argv if item != "--json"]
    explicit_ui_port = _has_option(raw_argv, "--port")
    try:
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        if exc.code and any(_looks_like_global_flag(a) for a in raw_argv):
            print(
                "hint: global flags (--config-file/--env/--author/--branch/--json) go BEFORE the "
                "subcommand, e.g. `cfg --env prod status`.",
                file=sys.stderr,
            )
        raise
    args.json = _resolve_json_mode(explicit_json=bool(args.json or json_mode))
    if args.cmd == "mcp":
        # the server pins the config it starts with, so --config-file must land in CFG_CONFIG first
        if args.config_file:
            os.environ["CFG_CONFIG"] = args.config_file
        try:
            from cfg.mcp.server import main as mcp_main
        except ModuleNotFoundError as exc:
            print(exc, file=sys.stderr)
            return EXIT_ARG
        mcp_main()
        return EXIT_OK
    if args.cmd == "demo":
        from cfg import demo

        return demo.stop() if args.stop else demo.run(step=args.step, keep=args.keep, pace=0.0 if args.fast else 0.6)
    if args.cmd == "ui":
        from cfg.ui.server import run_ui

        return run_ui(
            config_file=args.config_file,
            env=args.env,
            author=args.author,
            host=args.host,
            port=args.port,
            open_browser=not args.no_open,
            allow_port_fallback=not explicit_ui_port,
        )
    if args.cmd == "identity-hash":
        try:
            token = _identity_hash_input(args)
            hashed = hash_token(token)
            _emit({"sha256": hashed, "fingerprint": hashed[7:12]}, json_mode=args.json)
            return EXIT_OK
        except ValueError as exc:
            _emit_error("error", str(exc), args)
            return EXIT_ARG
    if args.cmd == "check-update":
        from cfg import update

        if args.snooze is not None:
            result = update.snooze(args.snooze)
            if args.json:
                _emit(result, json_mode=True)
            else:
                print(f"Update reminders snoozed for {result['days']} days.")
            return EXIT_OK
        status = update.check(force=True)
        if args.json:
            _emit(status.to_json(), json_mode=True)
        elif status.disabled:
            print(f"Update check is disabled (CFGIT_NO_UPDATE_CHECK is set). Installed: {status.installed}.")
        elif status.message:
            print(status.message)
        else:
            print(f"cfgit {status.installed} is up to date.")
        return EXIT_OK
    try:
        project = load_config(args.config_file)
        # promote writes to --to, so that is the env whose identity/permissions/warnings apply
        engine = _engine(project, args.to_env if args.cmd == "promote" else args.env, author=args.author)
        engine.skip_validation = bool(getattr(args, "no_validate", False))
        _warn_open_mode(engine, args)
        result, code = _dispatch(engine, args)
        # a promote runs against --to: its remedies (e.g. drift in prod) must name that env
        _emit(result, json_mode=args.json, record=getattr(args, "record", None),
              env=args.to_env if args.cmd == "promote" else None)
        _maybe_update_nudge(args)
        return code
    except AmbiguousConfig as exc:
        _emit_error("bad_config", str(exc), args, exc=exc)
        return EXIT_INVARIANT
    except (StaleHead, StaleLive) as exc:
        _emit_error("changed_outside_cfgit", str(exc), args, exc=exc)
        return EXIT_DIRTY
    except PermissionDenied as exc:
        _emit_error("forbidden", str(exc), args, exc=exc)
        return EXIT_FORBIDDEN
    except IdentityError as exc:
        _emit_error("identity_required", str(exc), args, exc=exc)
        return EXIT_FORBIDDEN
    except AtomicityUnavailable as exc:
        _emit_error("atomicity_unavailable", str(exc), args, exc=exc)
        return EXIT_STORAGE
    except CommitOutcomeUnknown as exc:
        _emit_error("commit_unknown", str(exc), args, exc=exc)
        return EXIT_STORAGE
    except NoSuchConfig as exc:
        _emit_error("not_found", str(exc), args, exc=exc)
        return EXIT_NOT_FOUND
    except (BranchingDisabled, SecretBlocked, ValueError, FileNotFoundError, KeyError) as exc:
        _emit_error("error", str(exc), args, exc=exc)
        return EXIT_ARG
    except Exception as exc:  # pragma: no cover - final CLI guard
        _emit_error("error", str(exc), args, exc=exc)
        return EXIT_STORAGE


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cfg")
    parser.add_argument("--config-file", default=os.environ.get("CFG_CONFIG"))
    parser.add_argument("--env", default=os.environ.get("CFG_ENV", "dev"))
    parser.add_argument("--author", default=None)
    parser.add_argument("--branch", default=None)
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init")
    sub.add_parser("whoami")

    p_branch = sub.add_parser("branch")
    branch_sub = p_branch.add_subparsers(dest="branch_cmd", required=True)
    branch_sub.add_parser("list")
    p_branch_create = branch_sub.add_parser("create")
    p_branch_create.add_argument("name")
    p_branch_create.add_argument("--from", dest="from_branch", default="main")
    p_branch_create.add_argument("-m", "--message", default=None)
    p_branch_delete = branch_sub.add_parser("delete")
    p_branch_delete.add_argument("name")
    p_branch_delete.add_argument("--dry-run", action="store_true", help="show what would be deleted; delete nothing")

    p_switch = sub.add_parser("switch")
    p_switch.add_argument("name")

    p_pr = sub.add_parser("pr")
    pr_sub = p_pr.add_subparsers(dest="pr_cmd", required=True)
    p_pr_create = pr_sub.add_parser("create")
    p_pr_create.add_argument("--base", default="main")
    p_pr_create.add_argument("--head", required=True)
    p_pr_create.add_argument("-m", "--message", required=True)
    p_pr_list = pr_sub.add_parser("list")
    p_pr_list.add_argument("--status", default=None)
    p_pr_show = pr_sub.add_parser("show")
    p_pr_show.add_argument("id")
    p_pr_close = pr_sub.add_parser("close")
    p_pr_close.add_argument("id")
    p_pr_merge = pr_sub.add_parser("merge")
    p_pr_merge.add_argument("id")
    p_pr_merge.add_argument("-m", "--message", default=None)
    p_pr_merge.add_argument("--dry-run", action="store_true", help="run every merge check and show each record's change; write nothing")
    p_pr_merge.add_argument("--no-validate", action="store_true", help="skip the collection validator (emergency; recorded in history)")

    p_import = sub.add_parser("import")
    p_import.add_argument("record", nargs="?")
    p_import.add_argument("--all", action="store_true")
    p_import.add_argument("--from", dest="from_file",
                          help="restore documents from a `cfg export` file (writes via the drift-guarded bulk-commit path)")
    p_import.add_argument("-m", "--message", default="initial import")
    p_import.add_argument("--allow-secret", action="store_true")
    p_import.add_argument("--allow-type-change", action="store_true",
                        help="allow replacing a live datetime/decimal/ObjectId with another type (audited in history)")
    p_import.add_argument("--dry-run", action="store_true", help="preview what would be imported (or, with --from, the bulk write) without writing")
    p_import.add_argument("--no-validate", action="store_true", help="skip the collection validator (emergency; recorded in history)")

    p_export = sub.add_parser("export", help="dump live documents to a portable, re-importable JSON snapshot")
    p_export.add_argument("record", nargs="?", help="one collection:id; omit to export every configured collection")
    p_export.add_argument("--out", help="write the snapshot to this file instead of stdout")

    p_doctor = sub.add_parser("doctor")
    p_doctor.add_argument("record", nargs="?")
    p_doctor.add_argument("--large-field-bytes", type=int, default=20000,
                          help="flag string fields at or above this size (default 20000)")
    p_doctor.add_argument("--status", action="store_true",
                          help="print a situational-awareness header (config, env, db, identity, reachability, drift)")

    p_status = sub.add_parser("status")
    p_status.add_argument("record", nargs="?")

    p_diff = sub.add_parser("diff")
    p_diff.add_argument("record")
    p_diff.add_argument("a", nargs="?", default="=HEAD")
    p_diff.add_argument("b", nargs="?", default="=live")

    p_impact = sub.add_parser("impact")
    p_impact.add_argument("record")
    p_impact.add_argument("a", nargs="?", default="=HEAD")
    p_impact.add_argument("b", nargs="?", default="=live")
    p_impact.add_argument("--from", dest="from_file", help="a proposed document (JSON file): impact before writing it")
    p_impact.add_argument("--llm", action="store_true")
    p_impact.add_argument("--provider")
    p_impact.add_argument("--model")
    p_impact.add_argument(
        "--against",
        action="append",
        metavar="RECORD",
        help="reason the change against these records only (repeat, or comma-separate). "
        "Without it, the whole system is used.",
    )

    p_commit = sub.add_parser("commit")
    p_commit.add_argument("record", nargs="?")
    p_commit.add_argument("--from", dest="from_file")
    p_commit.add_argument(
        "--bulk-from",
        dest="bulk_from_file",
        help="JSON file containing a list/map of record+doc items to commit as one batch intent",
    )
    p_commit.add_argument("-m", "--message")
    p_commit.add_argument("--allow-secret", action="store_true")
    p_commit.add_argument("--allow-type-change", action="store_true",
                        help="allow replacing a live datetime/decimal/ObjectId with another type (audited in history)")
    p_commit.add_argument(
        "--dry-run",
        action="store_true",
        help="preview the delta and exit without writing; works with --from (single) and --bulk-from (per-record)",
    )
    p_commit.add_argument("--no-validate", action="store_true", help="skip the collection validator (emergency; recorded in history)")

    p_set = sub.add_parser("set", help="edit fields in place; routes through commit (drift-guarded)")
    p_set.add_argument("record")
    p_set.add_argument("assignments", nargs="+", metavar="field=value",
                       help="dotted paths, JSON-coerced (enabled=true, n=5); str: forces a string (v=str:1.0); "
                            "field+=x appends to a list if absent, field-=x removes every x")
    p_set.add_argument("-m", "--message")
    p_set.add_argument("--allow-secret", action="store_true")
    p_set.add_argument("--allow-type-change", action="store_true",
                        help="allow replacing a live datetime/decimal/ObjectId with another type (audited in history)")
    p_set.add_argument("--dry-run", action="store_true", help="preview the delta without writing")
    p_set.add_argument("--no-validate", action="store_true", help="skip the collection validator (emergency; recorded in history)")

    p_edit = sub.add_parser("edit", help="open the live document in $EDITOR and commit the delta")
    p_edit.add_argument("record")
    p_edit.add_argument("-m", "--message")
    p_edit.add_argument("--allow-secret", action="store_true")
    p_edit.add_argument("--allow-type-change", action="store_true",
                        help="allow replacing a live datetime/decimal/ObjectId with another type (audited in history)")
    p_edit.add_argument("--no-validate", action="store_true", help="skip the collection validator (emergency; recorded in history)")

    p_add = sub.add_parser("add", help="create a record: insert the live doc and record version 1")
    p_add.add_argument("record")
    p_add.add_argument("--from", dest="from_file", required=True, help="JSON file with the new document")
    p_add.add_argument("-m", "--message")
    p_add.add_argument("--allow-secret", action="store_true")
    p_add.add_argument("--dry-run", action="store_true", help="validate and show the version without writing")
    p_add.add_argument("--no-validate", action="store_true", help="skip the collection validator (emergency; recorded in history)")

    p_rm = sub.add_parser("rm", help="delete a record, keeping a tombstone version in history")
    p_rm.add_argument("record")
    p_rm.add_argument("-m", "--message")
    p_rm.add_argument("--dry-run", action="store_true", help="show what would be deleted and who references it")
    p_rm.add_argument("--force", action="store_true", help="delete even if other records mention this id")

    p_promote = sub.add_parser("promote", help="copy a record's version from one env to another")
    p_promote.add_argument("record", nargs="?")
    p_promote.add_argument("--from", dest="from_env", required=True, help="source env")
    p_promote.add_argument("--to", dest="to_env", required=True, help="target env (written through its own rules)")
    p_promote.add_argument("--ref", default="=live", help="source version: =live (default), @<seq>, tag:<name>, oid")
    p_promote.add_argument("--tag", help="promote every record carrying this tag in the source env")
    p_promote.add_argument("-m", "--message")
    p_promote.add_argument("--dry-run", action="store_true", help="show the target diff and impact without writing")
    p_promote.add_argument("--allow-secret", action="store_true")
    p_promote.add_argument("--allow-type-change", action="store_true",
                           help="allow replacing a live datetime/decimal/ObjectId with another type (audited in history)")
    p_promote.add_argument("--no-validate", action="store_true", help="skip the collection validator (emergency; recorded in history)")

    p_log = sub.add_parser("log")
    p_log.add_argument("record", nargs="?")
    p_log.add_argument("-n", "--limit", type=int, default=20)
    p_log.add_argument("--since", help="only entries recorded at/after this ISO date/time, or a relative 7d / 12h")

    p_show = sub.add_parser("show")
    p_show.add_argument("record")
    p_show.add_argument("ref")

    p_adopt = sub.add_parser("adopt")
    p_adopt.add_argument("record", nargs="?")
    p_adopt.add_argument("--all", action="store_true")
    p_adopt.add_argument("-m", "--message", required=True)
    p_adopt.add_argument("--allow-secret", action="store_true")
    p_adopt.add_argument("--dry-run", action="store_true", help="show each drifted record's change from HEAD to live; write nothing")

    p_restore = sub.add_parser("restore")
    p_restore.add_argument("record", nargs="?")
    p_restore.add_argument("ref", nargs="?")
    p_restore.add_argument("--as-of", dest="as_of")
    p_restore.add_argument("--tag", dest="tag")
    p_restore.add_argument("--dry-run", action="store_true")
    p_restore.add_argument("--discard-drift", action="store_true",
                           help="single record: overwrite a live doc changed outside cfgit (the discarded doc is kept in history meta)")
    p_restore.add_argument("-m", "--message", required=True)
    p_restore.add_argument("--no-validate", action="store_true", help="skip the collection validator (emergency; recorded in history)")

    p_tag = sub.add_parser("tag", help="label every record's current version; with no name, list the tags")
    p_tag.add_argument("name", nargs="?", help="omit to list existing tags")
    p_tag.add_argument("--force", action="store_true", help="reuse a tag name that already exists (moves the rollback point)")

    sub.add_parser("fsck")

    p_identity_hash = sub.add_parser("identity-hash")
    p_identity_hash.add_argument("token", nargs="?")
    p_identity_hash.add_argument("--stdin", action="store_true")

    p_update = sub.add_parser("check-update", help="check PyPI for a newer cfgit (never upgrades for you)")
    p_update.add_argument("--snooze", nargs="?", type=int, const=30, default=None,
                          metavar="DAYS", help="silence the update nudge for DAYS (default 30)")

    p_ui = sub.add_parser("ui")
    p_ui.add_argument("--host", default="127.0.0.1")
    p_ui.add_argument("--port", type=int, default=8765)
    p_ui.add_argument("--no-open", action="store_true")

    sub.add_parser("mcp", help="run the MCP server over stdio (same as cfg-mcp; needs the [mcp] extra)")

    p_demo = sub.add_parser("demo", help="try cfgit on a throwaway database with sample configs (nothing to set up)")
    p_demo.add_argument("--step", action="store_true", help="wait for Enter between steps")
    p_demo.add_argument("--fast", action="store_true", help="no pauses between steps")
    p_demo.add_argument("--keep", action="store_true",
                        help="leave the demo database running afterwards (to try commands or hand it to an agent)")
    p_demo.add_argument("--stop", action="store_true", help="stop a database left running by --keep")
    return parser


def _resolve_json_mode(*, explicit_json: bool, isatty: bool | None = None) -> bool:
    """Decide whether output is machine JSON.

    Precedence: explicit --json always wins; else CFG_OUTPUT (json|human|auto); else `auto`.
    `auto` = human when stdout is a TTY, JSON when piped/redirected — so interactive users get
    prose while pipelines keep parseable JSON with no flag.
    """
    if explicit_json:
        return True
    mode = (os.environ.get("CFG_OUTPUT") or "auto").strip().lower()
    if mode == "json":
        return True
    if mode == "human":
        return False
    tty = sys.stdout.isatty() if isatty is None else isatty
    return not tty  # auto: JSON when NOT a tty


_GLOBAL_FLAGS = ("--config-file", "--env", "--author", "--branch")


def _looks_like_global_flag(arg: str) -> bool:
    return any(arg == g or arg.startswith(g + "=") for g in _GLOBAL_FLAGS)


def _has_option(argv: list[str], name: str) -> bool:
    return any(item == name or item.startswith(f"{name}=") for item in argv)


def _dispatch(engine: Engine, args: argparse.Namespace) -> tuple[Any, int]:
    if args.cmd == "init":
        result = engine.init()
        violations = result["invariant_violations"]
        return _plain_init(result), EXIT_INVARIANT if violations else EXIT_OK

    if args.cmd == "whoami":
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
        }, EXIT_OK

    if args.cmd == "branch":
        if args.branch_cmd == "list":
            return engine.branch_list(), EXIT_OK
        if args.branch_cmd == "create":
            return engine.branch_create(args.name, from_branch=args.from_branch, message=args.message), EXIT_OK
        if args.branch_cmd == "delete":
            return engine.branch_delete(args.name, dry_run=args.dry_run), EXIT_OK
        raise ValueError(f"unknown branch command: {args.branch_cmd}")

    if args.cmd == "switch":
        result = engine.branch_current(args.name)
        _write_state(engine.config, engine.env, result["branch"])
        return {**result, "state": "switched"}, EXIT_OK

    if args.cmd == "pr":
        if args.pr_cmd == "create":
            return engine.pr_create(base=args.base, head=args.head, message=args.message), EXIT_OK
        if args.pr_cmd == "list":
            return engine.pr_list(status=args.status), EXIT_OK
        if args.pr_cmd == "show":
            return engine.pr_show(args.id), EXIT_OK
        if args.pr_cmd == "close":
            return engine.pr_close(args.id), EXIT_OK
        if args.pr_cmd == "merge":
            from cfg.interfaces.actions import pr_merge as pr_merge_action

            return pr_merge_action(engine, args.id, message=args.message, dry_run=args.dry_run)
        raise ValueError(f"unknown PR command: {args.pr_cmd}")

    if args.cmd == "import":
        if getattr(args, "from_file", None):
            from cfg.interfaces.actions import import_from_file

            return import_from_file(
                engine,
                _load_json_any(args.from_file),
                message=args.message if args.message != "initial import" else "import from export file",
                allow_secret=args.allow_secret,
                allow_type_change=args.allow_type_change,
                dry_run=args.dry_run,
            )
        if not args.all and not args.record:
            raise ValueError("import needs --all, a record, or --from <export.json>")
        result = engine.import_records(
            _parse_record(args.record) if args.record else None,
            message=args.message,
            allow_secret=args.allow_secret,
            dry_run=args.dry_run,
        )
        return result, EXIT_OK

    if args.cmd == "export":
        from cfg.interfaces.actions import export_records as _export_action

        report, _ = _export_action(engine, args.record if args.record else None)
        warning = report.pop("warning", None)
        if warning:
            print(f"⚠ {warning}", file=sys.stderr)
        if getattr(args, "out", None):
            Path(args.out).write_text(json.dumps(_to_json(report), indent=2), encoding="utf-8")
            return {"state": "exported", "out": args.out, "count": report["count"]}, EXIT_OK
        return report, EXIT_OK

    if args.cmd == "status":
        rows = engine.status(_parse_record(args.record) if args.record else None)
        code = EXIT_DIRTY if any(r.state == "changed_outside_cfgit" for r in rows) else EXIT_OK
        return rows, code

    if args.cmd == "doctor":
        if getattr(args, "status", False):
            from cfg.interfaces.actions import status_report

            report, code = status_report(engine)
            report["text"] = _format_status_report(report)
            return report, code
        report = engine.doctor(
            _parse_record(args.record) if args.record else None,
            large_field_bytes=args.large_field_bytes,
        )
        report["text"] = _format_doctor(report)
        code = EXIT_OK if report["ok"] else EXIT_DIRTY
        return report, code

    if args.cmd == "diff":
        if ".." in args.record and ":" not in args.record:
            return engine.branch_diff(args.record), EXIT_OK
        changes = engine.diff(_parse_record(args.record), args.a, args.b)
        return {"changes": changes, "text": format_diff(changes)}, EXIT_OK

    if args.cmd == "impact":
        from cfg.interfaces.actions import impact

        against = None
        if args.against:
            against = [
                part.strip()
                for entry in args.against
                for part in str(entry).split(",")
                if part.strip()
            ] or None
        return impact(
            engine,
            args.record,
            a=args.a,
            b=args.b,
            proposed=_load_json_any(args.from_file) if args.from_file else None,
            use_llm=args.llm,
            provider=args.provider,
            model=args.model,
            against=against,
        )

    if args.cmd == "commit":
        branch = _active_branch(engine.config, engine.env, args)
        if args.bulk_from_file:
            if args.record or args.from_file:
                raise ValueError("bulk commit uses --bulk-from without record or --from")
            from cfg.interfaces.actions import bulk_commit_exit_code, bulk_commit_preview, parse_bulk_commit_items

            items = parse_bulk_commit_items(_load_json_any(args.bulk_from_file))
            if args.dry_run:
                if branch != engine.config.branches.default_branch:
                    result = engine.branch_commit_many(branch, items, message=args.message or "", dry_run=True,
                                                       allow_secret=args.allow_secret,
                                                       allow_type_change=args.allow_type_change)
                    return result, bulk_commit_exit_code(result)
                return bulk_commit_preview(engine, items, allow_type_change=args.allow_type_change), EXIT_OK
            if not args.message:
                raise ValueError("bulk commit needs -m/--message")
            if branch != engine.config.branches.default_branch:
                result = engine.branch_commit_many(
                    branch,
                    items,
                    message=args.message,
                    allow_secret=args.allow_secret,
                    allow_type_change=args.allow_type_change,
                )
            else:
                result = engine.commit_many(
                    items,
                    message=args.message,
                    allow_secret=args.allow_secret,
                    allow_type_change=args.allow_type_change,
                )
            return result, bulk_commit_exit_code(result)
        if not args.record or not args.from_file:
            raise ValueError("commit needs record and --from, or --bulk-from")
        doc = _load_json_file(args.from_file)
        if getattr(args, "dry_run", False):
            if branch != engine.config.branches.default_branch:
                return engine.branch_commit(branch, _parse_record(args.record), doc, message=args.message or "",
                                            allow_secret=args.allow_secret,
                                            allow_type_change=args.allow_type_change, dry_run=True), EXIT_OK
            result = engine.commit_preview(
                _parse_record(args.record),
                doc,
                allow_secret=args.allow_secret,
                allow_type_change=args.allow_type_change,
            )
            return result, EXIT_OK
        if not args.message:
            raise ValueError("commit needs -m/--message")
        if branch != engine.config.branches.default_branch:
            result = engine.branch_commit(
                branch,
                _parse_record(args.record),
                doc,
                message=args.message,
                allow_secret=args.allow_secret,
                allow_type_change=args.allow_type_change,
            )
        else:
            result = engine.commit(
                _parse_record(args.record),
                doc,
                message=args.message,
                allow_secret=args.allow_secret,
                allow_type_change=args.allow_type_change,
            )
        code = EXIT_DIRTY if result.get("state") == "changed_outside_cfgit" else EXIT_OK
        return result, code

    if args.cmd == "set":
        from cfg.interfaces.actions import parse_assignments, set_fields

        if not args.dry_run and not args.message:
            raise ValueError("set needs -m/--message (or --dry-run to preview)")
        return set_fields(
            engine,
            args.record,
            parse_assignments(args.assignments),
            message=args.message or "(dry-run)",
            allow_secret=args.allow_secret,
            allow_type_change=args.allow_type_change,
            dry_run=args.dry_run,
        )

    if args.cmd == "edit":
        if not args.message:
            raise ValueError("edit needs -m/--message")
        ref = _parse_record(args.record)
        live = engine.adapter.get_record(ref.collection, ref.record_id)
        if live is None:
            raise NoSuchConfig(f"{ref.collection}:{ref.record_id}")
        base_live_oid = hash_doc(live, engine.config.collection(ref.collection))
        edited = _edit_in_editor(live)
        # refuse (stale_base) if someone else wrote while the editor was open
        result = engine.commit(
            ref, edited, message=args.message,
            allow_secret=args.allow_secret, allow_type_change=args.allow_type_change,
            base_live_oid=base_live_oid,
        )
        if result.get("state") in {"changed_outside_cfgit", "stale_base"}:
            # keep the user's work: they reopen with cfg edit and re-apply from this file
            saved = _save_rejected_edit(ref, edited)
            result = {**result, "your_edit_saved_to": saved,
                      "hint": f"rerun cfg edit {args.record} and re-apply your change (copy is in {saved})"}
            return result, EXIT_DIRTY
        return result, EXIT_OK

    if args.cmd == "add":
        from cfg.interfaces.actions import add as _add

        if not args.dry_run and not args.message:
            raise ValueError("add needs -m/--message (or --dry-run to preview)")
        return _add(
            engine,
            args.record,
            _load_json_file(args.from_file),
            message=args.message or "(dry-run)",
            allow_secret=args.allow_secret,
            dry_run=args.dry_run,
        )

    if args.cmd == "promote":
        from cfg.interfaces.actions import promote as _promote

        if not args.dry_run and not args.message:
            raise ValueError("promote needs -m/--message (or --dry-run to preview)")
        return _promote(
            engine,
            args.record,
            from_env=args.from_env,
            ref=args.ref,
            tag=args.tag,
            message=args.message or "(dry-run)",
            allow_secret=args.allow_secret,
            allow_type_change=args.allow_type_change,
            dry_run=args.dry_run,
        )

    if args.cmd == "rm":
        from cfg.interfaces.actions import rm as _rm

        if not args.dry_run and not args.message:
            raise ValueError("rm needs -m/--message (or --dry-run to preview)")
        return _rm(engine, args.record, message=args.message or "(dry-run)", dry_run=args.dry_run, force=args.force)

    if args.cmd == "log":
        branch = _active_branch(engine.config, engine.env, args)
        if branch != engine.config.branches.default_branch:
            if args.record:
                raise ValueError("branch log does not take a record in v1")
            return engine.branch_log(branch, limit=args.limit), EXIT_OK
        if not args.record:
            raise ValueError("log needs a record on main, or switch/select a branch")
        from cfg.interfaces.actions import log as _log

        return _log(engine, args.record, limit=args.limit, since=args.since)

    if args.cmd == "show":
        from cfg.interfaces.actions import show

        return show(engine, args.record, args.ref)

    if args.cmd == "adopt":
        if args.dry_run:
            from cfg.interfaces.actions import adopt as adopt_action

            return adopt_action(engine, args.record, all_records=args.all, message=args.message, dry_run=True)
        if args.all:
            results = []
            for row in engine.status():
                if row.state == "changed_outside_cfgit":
                    result = engine.adopt(
                        RecordRef(row.collection, row.record_id),
                        message=args.message,
                        allow_secret=args.allow_secret,
                    )
                    results.append({"collection": row.collection, "record_id": row.record_id, **result})
            return results, EXIT_OK
        if not args.record:
            raise ValueError("adopt needs --all or a record")
        return engine.adopt(
            _parse_record(args.record),
            message=args.message,
            allow_secret=args.allow_secret,
        ), EXIT_OK

    if args.cmd == "restore":
        if args.as_of and args.tag:
            raise ValueError("restore accepts only one of --as-of or --tag")
        if args.as_of:
            if args.record or args.ref:
                raise ValueError("restore --as-of restores all records; omit record and ref")
            result = engine.restore_system_as_of(
                _parse_when(args.as_of),
                message=args.message,
                dry_run=args.dry_run,
            )
            code = _restore_exit_code(result)
            return result, code
        if args.tag:
            if args.record or args.ref:
                raise ValueError("restore --tag restores all records; omit record and ref")
            result = engine.restore_system_tag(args.tag, message=args.message, dry_run=args.dry_run)
            code = _restore_exit_code(result)
            return result, code
        if not args.record or not args.ref:
            raise ValueError("restore needs record and ref, or --as-of/--tag")
        result = engine.restore(_parse_record(args.record), args.ref, message=args.message, dry_run=args.dry_run,
                                discard_drift=args.discard_drift)
        if args.dry_run:
            return result, _restore_exit_code(result)
        code = EXIT_DIRTY if result.get("state") == "changed_outside_cfgit" else EXIT_OK
        return result, code

    if args.cmd == "tag":
        if args.name is None:
            return engine.tag_list(), EXIT_OK
        return engine.tag(args.name, force=args.force), EXIT_OK

    if args.cmd == "fsck":
        return {
            "invariant_violations": engine.adapter.check_runtime_invariant(),
            "atomicity": engine.adapter.check_atomicity_scope(),
            "reconcile": engine.adapter.reconcile(),
        }, EXIT_OK

    raise ValueError(f"unknown command: {args.cmd}")


def _engine(project: ProjectConfig, env_name: str, *, author: str | None) -> Engine:
    if env_name not in project.envs:
        raise ValueError(f"unknown env: {env_name}")
    env = project.envs[env_name]
    if env.database == "mongo":
        from cfg.adapters.mongo import MongoAdapter

        adapter = MongoAdapter(project=project, env_name=env_name)
    elif env.database == "postgres":
        from cfg.adapters.postgres import PostgresAdapter

        adapter = PostgresAdapter(project=project, env_name=env_name)
    else:
        raise ValueError(f"unsupported database for v1 slice: {env.database}")

    identity = resolve_identity(env, adapter, explicit_author=author)
    return Engine(project, adapter, env=env_name, identity=identity)


def _active_branch(project: ProjectConfig, env: str, args: argparse.Namespace) -> str:
    if args.branch:
        return str(args.branch)
    if not project.branches.enabled:
        return project.branches.default_branch
    state = _read_state(project)
    if state.get("env") == env and state.get("branch"):
        return str(state["branch"])
    return project.branches.default_branch


def _state_path(project: ProjectConfig) -> Path:
    return project.path.parent / ".cfgit" / "state.json"


def _read_state(project: ProjectConfig) -> dict[str, Any]:
    path = _state_path(project)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(project: ProjectConfig, env: str, branch: str) -> None:
    path = _state_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"env": env, "branch": branch}, indent=2, sort_keys=True), encoding="utf-8")


def _parse_record(raw: str | None) -> RecordRef:
    if not raw or ":" not in raw:
        raise ValueError("record must be collection:id, for example agent_configs:agent_planner")
    collection, record_id = raw.split(":", 1)
    if not collection or not record_id:
        raise ValueError("record must be collection:id")
    return RecordRef(collection, record_id)


def _load_json_file(path: str) -> dict[str, Any]:
    data = _load_json_any(path)
    if not isinstance(data, dict):
        raise ValueError("--from file must contain one JSON object")
    return data


def _load_json_any(path: str) -> Any:
    with Path(path).open("r", encoding="utf-8") as f:
        return json.load(f)


_MUTATING_CMDS = {"commit", "set", "edit", "adopt", "import", "restore", "add", "rm", "promote"}

# Cheap, read-only commands safe to piggyback a throttled update check onto — never a write path,
# so a version check never sits in front of a prod mutation.
_READ_COMMANDS = {"status", "doctor", "whoami", "log"}


def _maybe_update_nudge(args: argparse.Namespace) -> None:
    """Deterministic npm/brew-style nudge: after a cheap read command, if a newer cfgit is on
    PyPI (throttled daily, snooze-aware, kill-switchable), print one line to stderr — but only
    for an interactive human (TTY, not --json). Never touches stdout; never raises."""
    if args.cmd not in _READ_COMMANDS or getattr(args, "json", False) or not sys.stdout.isatty():
        return
    try:
        from cfg import update

        status = update.check()
        if status.message:
            print(status.message, file=sys.stderr)
    except Exception:  # noqa: BLE001 - a nudge must never break the command
        pass


def _warn_open_mode(engine: Engine, args: argparse.Namespace) -> None:
    """Loud stderr warning when a mutating command runs against a needs_approval env still in
    identity.mode="open" (writes succeed unaudited). Suppress with CFG_WARN_OPEN_MODE=0."""
    if args.cmd not in _MUTATING_CMDS:
        return
    if os.environ.get("CFG_WARN_OPEN_MODE", "1") in ("0", "false", "no"):
        return
    env = engine.config.envs.get(engine.env)
    if env is None:
        return
    if remedy.open_mode_on_guarded_env(needs_approval=env.needs_approval, identity_mode=env.identity.mode):
        print(f"⚠ {remedy.OPEN_MODE_WARNING}", file=sys.stderr)


def _save_rejected_edit(ref: RecordRef, edited: dict[str, Any]) -> str:
    import tempfile

    safe = f"{ref.collection}-{ref.record_id}".replace("/", "_")
    fd, path = tempfile.mkstemp(prefix=f"cfg-edit-{safe}-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(_to_json(encode_extended_json(edited)), indent=2, sort_keys=True))
    return path


def _edit_in_editor(doc: dict[str, Any]) -> dict[str, Any]:
    """Write `doc` as pretty Extended JSON to a temp file, open it in $EDITOR, and reparse on
    save. Dates appear as {"$date": ...} so they keep their type; commit decodes them."""
    import subprocess
    import tempfile

    editor = os.environ.get("CFG_EDITOR") or os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
        tf.write(json.dumps(_to_json(encode_extended_json(doc)), indent=2, sort_keys=True))
        temp_path = tf.name
    try:
        proc = subprocess.run([*editor.split(), temp_path])
        if proc.returncode != 0:
            raise ValueError(f"editor '{editor}' exited with status {proc.returncode}; aborting edit")
        with open(temp_path, "r", encoding="utf-8") as f:
            raw = f.read()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"edited document is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("edited document must be a JSON object")
        return data
    finally:
        try:
            os.unlink(temp_path)
        except OSError:
            pass


def _parse_when(raw: str) -> datetime:
    from cfg.interfaces.actions import parse_when

    return parse_when(raw)


def _format_status_report(r: dict[str, Any]) -> str:
    reach = "reachable" if r.get("reachable") else "UNREACHABLE"
    lines = [
        f"config:   {r.get('config_file')}",
        f"env:      {r.get('env')} ({r.get('database')})   db: {r.get('db')}",
        f"identity: mode={r.get('identity_mode')}  authenticated={str(r.get('authenticated')).lower()}  "
        f"permission={r.get('permission_mode')}",
        f"store:    {reach}   tracked: {r.get('tracked')}   drift: {r.get('drift')}",
    ]
    for warning in r.get("warnings") or []:
        lines.append(f"⚠ {warning}")
    for nudge in r.get("nudges") or []:
        lines.append(f"→ {nudge}")
    return "\n".join(lines)


def _format_doctor(report: dict[str, Any]) -> str:
    lines: list[str] = []
    n = report.get("scanned", 0)
    if report.get("ok"):
        lines.append(f"doctor: {n} live record(s) scanned, no blockers. Safe to import.")
        return "\n".join(lines)
    sb = report.get("secret_blocks", [])
    lf = report.get("large_fields", [])
    ki = report.get("key_issues", [])
    vf = report.get("validation_failures", [])
    lines.append(
        f"doctor: {n} live record(s) scanned: {len(sb)} secret block(s), "
        f"{len(lf)} large field(s), {len(ki)} key issue(s), {len(vf)} invalid record(s)."
    )
    if vf:
        lines.append("")
        lines.append("Live records failing their collection validator (the next write to them will refuse):")
        for row in vf:
            lines.append(f"  {row['collection']}:{row['record_id']}")
            for problem in row["problems"][:5]:
                lines.append(f"    - {problem}")
    if ki:
        lines.append("")
        lines.append("Key / live-rule issues (fix id_field or live_when before import):")
        for issue in ki:
            lines.append(f"  {issue}")
    if sb:
        has_value = any(g["kind"] == "value" for g in sb)
        lines.append("")
        lines.append("Secret-deny matches (would refuse import). Two ways to resolve each:")
        lines.append("  - secret_fields = strip the value from history (use when the field is NOT")
        lines.append("    needed in the record, or is schema structure).")
        lines.append("  - import/commit --allow-secret = STORE the real value in history (use when")
        lines.append("    the key must stay in the record so restore writes it back; value is then")
        lines.append("    in cfgit history in plaintext).")
        for g in sb:
            tag = "real value" if g["kind"] == "value" else "field name"
            lines.append(f"  {g['collection']}: {g['path']}  [{tag}: {g['pattern']}]  "
                         f"x{g['count']} (e.g. {g['example']})")
        if has_value:
            lines.append("  ! at least one match is a REAL secret VALUE: if that key must live in")
            lines.append("    the record, keep it OUT of secret_fields and import with --allow-secret.")
    if lf:
        lines.append("")
        kb = report.get("large_field_bytes", 0) // 1000
        lines.append(f"Large fields (>= {kb}KB; consider ignore_fields to keep diffs readable):")
        for g in lf:
            lines.append(f"  {g['collection']}: {g['path']}  up to {g['max_bytes']//1000}KB  x{g['count']}")
    sug = report.get("suggestions", {})
    if sug:
        lines.append("")
        lines.append("Paste-ready fixes (per collection in .cfg.toml):")
        for coll in sorted(sug):
            entry = sug[coll]
            lines.append(f"  # [[collection]] name = \"{coll}\"")
            if entry.get("secret_fields"):
                joined = ", ".join(f'"{p}"' for p in sorted(set(entry["secret_fields"])))
                lines.append(f"  secret_fields = [{joined}]")
            if entry.get("ignore_fields"):
                joined = ", ".join(f'"{p}"' for p in sorted(set(entry["ignore_fields"])))
                lines.append(f"  ignore_fields = [{joined}]")
    return "\n".join(lines)


def _emit(value: Any, *, json_mode: bool, record: str | None = None, env: str | None = None) -> None:
    if json_mode:
        print(json.dumps(_to_json(value), indent=2, sort_keys=True))
        # remedy still goes to stderr so JSON stdout stays a clean parseable stream
        _emit_result_remedy(value, record, env)
        return
    if isinstance(value, list):
        for item in value:
            print(_format_item(item))
            if isinstance(item, dict) and item.get("changes"):
                print("  " + format_diff(item["changes"]).replace("\n", "\n  "))
            for warning in (item.get("warnings") or []) if isinstance(item, dict) else []:
                print(f"  warning: {warning['path']}: {warning['warning']}")
        _emit_result_remedy(value, record, env)
        return
    if isinstance(value, dict) and "text" in value and ("changes" in value or "secret_blocks" in value or "reachable" in value):
        if value.get("state") and "changes" in value:
            print(_human_result(value, record))  # a preview: say what it is, then the diff
        else:
            print(value["text"])
        _emit_result_remedy(value, record, env)
        return
    if isinstance(value, dict) and "state" in value:
        print(_human_result(value, record))
        _emit_result_remedy(value, record, env)
        return
    print(_human_value(value))
    _emit_result_remedy(value, record, env)


_DONE_WORDS = {
    "committed": "committed", "added": "created", "restored": "restored", "restored_deleted": "restored (re-created)",
    "adopted": "adopted", "imported": "imported", "deleted": "deleted", "merged": "merged", "tagged": "tagged",
    "noop": "no change (already this version)", "unchanged": "no change", "would_commit": "would commit (dry run)",
    "would_add": "would create (dry run)", "would_delete": "would delete (dry run)", "would_import": "would import (dry run)",
    "would_adopt": "would adopt (dry run)", "would_restore": "would restore (dry run)", "dry_run": "dry run",
}


def _human_result(value: dict[str, Any], record: str | None) -> str:
    """One readable block for a write/preview result instead of a JSON line: what happened to
    which record (and version), then reasons, warnings, per-record results and the diff."""
    rec = _record_from_dict(value) or value.get("record") or record
    state = str(value.get("state"))
    head = _DONE_WORDS.get(state, state.replace("_", " "))
    if rec:
        head = f"{rec}: {head}"
    if value.get("seq") is not None:
        head += f" @{value['seq']}"
    if value.get("oid"):
        head += f"  {str(value['oid'])[:12]}"
    lines = [head]
    for key in ("reason", "hint", "message"):
        if value.get(key):
            lines.append(f"  {value[key]}")
    if value.get("from") and isinstance(value["from"], dict) and value["from"].get("env"):
        src = value["from"]
        lines.append(f"  from {src['env']}" + (f" @{src['seq']}" if src.get("seq") is not None else ""))
    for item in value.get("blocked") or []:
        lines.append(f"  blocked: {_format_item(item)}")
    for item in value.get("failed") or []:
        lines.append(f"  failed: {_format_item(item)}")
    for item in value.get("results") or []:
        lines.append(f"  {_format_item(item)}")
    for rec_fields in value.get("records") or []:
        if isinstance(rec_fields, dict) and rec_fields.get("fields"):
            lines.append(f"  {rec_fields.get('record')}: would remove {', '.join(rec_fields['fields'])}")
    impact = value.get("impact") or {}
    refs = impact.get("affected_records") or []
    code = impact.get("code_references") or []
    if refs:
        lines.append("  referenced by: " + ", ".join(f"{r['collection']}:{r['record_id']}" for r in refs))
    for match in code:
        lines.append(f"  code: {match.get('path', match.get('file'))}:{match['line']}  {match['text']}")
    for warning in value.get("warnings") or []:
        lines.append(f"  warning: {warning['path']}: {warning['warning']}" if isinstance(warning, dict) else f"  warning: {warning}")
    if value.get("changes"):
        lines.append("  " + format_diff(value["changes"]).replace("\n", "\n  "))
    return "\n".join(lines)


def _human_value(value: Any) -> str:
    """Anything without a state (whoami, fsck, export, ...): `key: value` lines; nested values
    as indented JSON. Not a one-line JSON dump."""
    if is_dataclass(value):
        value = asdict(value)
    if not isinstance(value, dict):
        return _format_item(value)
    if {"collection", "record_id"} <= set(value) or not value:
        return _format_item(value)
    lines = []
    for key, item in value.items():
        item = _to_json(item)  # dataclasses and datetimes become plain JSON values first
        if isinstance(item, (dict, list)):
            rendered = json.dumps(_to_json(item), indent=2, sort_keys=True, ensure_ascii=False)
            lines.append(f"{key}:\n  " + rendered.replace("\n", "\n  "))
        else:
            lines.append(f"{key}: {_to_json(item)}")
    return "\n".join(lines)


def _emit_result_remedy(value: Any, record: str | None = None, env: str | None = None) -> None:
    """After a terminal-state success/dirty result, print the self-teaching remedy to stderr
    (kept off stdout so piped output stays clean)."""
    state = None
    rec = record
    if isinstance(value, dict):
        state = value.get("state")
        rec = _record_from_dict(value) or record
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and item.get("state") in {"changed_outside_cfgit", "missing", "failed"}:
                state = item.get("state")
                rec = _record_from_dict(item) or record
                break
    if not state:
        return
    source = value.get("from") if isinstance(value, dict) and isinstance(value.get("from"), dict) else {}
    nxt = remedy.next_for(state=state, record=rec, env=env, from_env=source.get("env"))
    if nxt:
        print(remedy.render_text(nxt), file=sys.stderr)


def _record_from_dict(value: dict[str, Any]) -> str | None:
    coll = value.get("collection")
    rid = value.get("record_id")
    if coll and rid:
        return f"{coll}:{rid}"
    return None


def _emit_error(status: str, message: str, args: argparse.Namespace, *, exc: Exception | None = None) -> None:
    if getattr(args, "json", False):
        print(json.dumps({"status": status, "message": message}, indent=2), file=sys.stderr)
    else:
        print(f"{status}: {message}", file=sys.stderr)
    nxt = remedy.next_for(
        status=status,
        error_class=exc.__class__.__name__ if exc else None,
        record=getattr(args, "record", None),
        message=message,
        env=getattr(args, "to_env", None) if getattr(args, "cmd", None) == "promote" else None,
    )
    if nxt:
        print(remedy.render_text(nxt), file=sys.stderr)


def _format_item(value: Any) -> str:
    if is_dataclass(value):
        value = asdict(value)
    if isinstance(value, dict):
        if {"collection", "record_id", "state"} <= set(value):
            return f"{value['collection']}:{value['record_id']} {value['state']}"
        if {"collection", "record_id", "seq", "oid"} <= set(value):
            return f"{value['collection']}:{value['record_id']} @{value['seq']} {str(value['oid'])[:12]}"
        return json.dumps(_to_json(value), sort_keys=True)
    return str(value)


def _to_json(value: Any) -> Any:
    if is_dataclass(value):
        return _to_json(asdict(value))
    if isinstance(value, dict):
        return {str(k): _to_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json(v) for v in value]
    if isinstance(value, datetime):
        # stores hand back naive UTC (Mongo) and aware datetimes; always print the offset
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()
    try:
        json.dumps(value)
        return value
    except TypeError:
        return str(value)


def _plain_init(result: dict[str, Any]) -> dict[str, Any]:
    atomic = result["atomic"]
    return {
        "atomic": asdict(atomic) if is_dataclass(atomic) else atomic,
        "invariant_violations": result["invariant_violations"],
        "branches": result.get("branches"),
    }


def _restore_exit_code(result: dict[str, Any]) -> int:
    if result.get("state") in {"blocked", "changed_outside_cfgit"}:
        return EXIT_DIRTY
    if result.get("state") == "partial":
        return EXIT_STORAGE
    return EXIT_OK


def _identity_hash_input(args: argparse.Namespace) -> str:
    if args.stdin:
        token = sys.stdin.read().strip()
    else:
        token = args.token or ""
    if not token:
        raise ValueError("identity-hash needs a token argument or --stdin")
    return token


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


if __name__ == "__main__":
    raise SystemExit(main())
