# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Find where application code reads a record by id (`code_refs` on a [[collection]])."""
from __future__ import annotations

import fnmatch
import os
from pathlib import Path
import re
from typing import Any

_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".mypy_cache", ".pytest_cache"}
_MAX_FILE_BYTES = 1_000_000
MAX_MATCHES = 50


def scan(code_refs: dict[str, Any], record_id: str, *, base_dir: Path) -> dict[str, Any]:
    """Search `roots` (relative to the config file) for `pattern`, with `{id}` replaced by the
    escaped record id. Returns {"checked": True, "matches": [{file, path, line, text}], "truncated",
    "missing_roots"}; `file` is absolute, `path` is relative to the config file when under it."""
    regex = re.compile(code_refs["pattern"].replace("{id}", re.escape(record_id)))
    globs = code_refs.get("globs") or []
    matches: list[dict[str, Any]] = []
    missing_roots: list[str] = []
    for root in code_refs["roots"]:
        root_path = Path(root).expanduser()
        root_path = root_path if root_path.is_absolute() else base_dir / root_path
        if not root_path.exists():
            missing_roots.append(str(root_path))
            continue
        for path in _files(root_path, globs):
            for number, text in _grep(path, regex):
                matches.append({"file": str(path), "path": _relative(path, base_dir), "line": number,
                                "text": text.strip()[:200]})
                if len(matches) >= MAX_MATCHES:
                    return {"checked": True, "matches": matches, "truncated": True, "missing_roots": missing_roots}
    return {"checked": True, "matches": matches, "truncated": False, "missing_roots": missing_roots}


def _files(root: Path, globs: list[str]):
    if root.is_file():
        yield root
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            if globs and not any(fnmatch.fnmatch(name, g) for g in globs):
                continue
            yield Path(dirpath) / name


def _grep(path: Path, regex: re.Pattern[str]):
    try:
        if path.stat().st_size > _MAX_FILE_BYTES:
            return
        with path.open("r", encoding="utf-8") as f:
            for number, line in enumerate(f, start=1):
                if regex.search(line):
                    yield number, line
    except (UnicodeDecodeError, OSError):
        return


def _relative(path: Path, base_dir: Path) -> str:
    try:
        return str(path.relative_to(base_dir))
    except ValueError:
        return str(path)
