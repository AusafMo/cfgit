# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Per-collection write-time validation (`validate = { schema = ... }` / `{ python = ... }`).

A validator returns a list of problems for a doc; any problem refuses the write. JSON Schema
validators see the doc's JSON view (datetimes as ISO strings, decimals as strings, ObjectIds
as hex), so `"format": "date-time"` works; Python validators get the doc as it will be written.
"""
from __future__ import annotations

from datetime import datetime
import importlib
import json
from pathlib import Path
import sys
from typing import Any, Callable

from cfg.core.codec import canonical_datetime, value_kind
from cfg.core.config import CollectionConfig

Validator = Callable[[dict[str, Any]], list[str]]


class ValidationFailed(ValueError):
    """A collection validator rejected a document about to be written."""

    def __init__(self, record: str, problems: list[str]) -> None:
        shown = "; ".join(problems[:8])
        more = f" (and {len(problems) - 8} more)" if len(problems) > 8 else ""
        super().__init__(
            f"{record} failed validation: {shown}{more}. Fix the document, or rerun with "
            f"--no-validate for an emergency (recorded in history)."
        )
        self.record = record
        self.problems = problems


def load_validator(coll: CollectionConfig, config_dir: Path) -> Validator | None:
    if coll.validate_schema:
        return _schema_validator(_resolve(coll.validate_schema, config_dir))
    if coll.validate_python:
        return _python_validator(coll.validate_python, config_dir)
    return None


def json_view(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): json_view(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_view(v) for v in value]
    if isinstance(value, datetime):
        return canonical_datetime(value)
    if value_kind(value) in {"decimal", "objectid"}:
        return str(value)
    return value


def _resolve(path: str, config_dir: Path) -> Path:
    p = Path(path).expanduser()
    return p if p.is_absolute() else config_dir / p


def _schema_validator(path: Path) -> Validator:
    try:
        import jsonschema
    except ModuleNotFoundError as exc:
        raise ModuleNotFoundError(
            "validate.schema needs the jsonschema package: pip install 'cfgit[validate]'"
        ) from exc
    schema = json.loads(path.read_text(encoding="utf-8"))
    cls = jsonschema.validators.validator_for(schema)
    cls.check_schema(schema)
    checker = cls(schema, format_checker=cls.FORMAT_CHECKER)

    def validate(doc: dict[str, Any]) -> list[str]:
        problems = []
        for error in sorted(checker.iter_errors(json_view(doc)), key=lambda e: list(e.absolute_path)):
            where = ".".join(str(p) for p in error.absolute_path) or "$"
            problems.append(f"{where}: {error.message}")
        return problems

    return validate


def _python_validator(target: str, config_dir: Path) -> Validator:
    module_name, sep, fn_name = target.partition(":")
    if not sep or not module_name or not fn_name:
        raise ValueError(f"validate.python must be 'module:function', got {target!r}")
    # let a validator module sit next to the config file
    added = str(config_dir) not in sys.path
    if added:
        sys.path.insert(0, str(config_dir))
    try:
        fn = getattr(importlib.import_module(module_name), fn_name)
    finally:
        if added:
            sys.path.remove(str(config_dir))

    def validate(doc: dict[str, Any]) -> list[str]:
        try:
            result = fn(doc)
        except Exception as exc:  # a crashing validator must not let the write through
            return [f"validator {target} raised {exc.__class__.__name__}: {exc}"]
        if not result:
            return []
        if isinstance(result, str):
            return [result]
        return [str(item) for item in result]

    return validate
