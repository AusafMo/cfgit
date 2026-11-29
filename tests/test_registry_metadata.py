# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""server.json is what the MCP registry lists; it must match the package it points at."""
from __future__ import annotations

import json
from pathlib import Path
import tomllib

from cfg.cli.main import _parser

ROOT = Path(__file__).resolve().parents[1]


def _server() -> dict:
    return json.loads((ROOT / "server.json").read_text(encoding="utf-8"))


def test_server_json_version_matches_the_package() -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    server = _server()
    assert server["version"] == version, "bump server.json with the release"
    assert [p["version"] for p in server["packages"]] == [version]


def test_readme_carries_the_registry_ownership_line() -> None:
    # the registry checks this exact line in the PyPI description (our README)
    lines = (ROOT / "README.md").read_text(encoding="utf-8").splitlines()
    assert f"<!-- mcp-name: {_server()['name']} -->" in lines


def test_registry_launch_runs_the_mcp_subcommand() -> None:
    # clients run `uvx --with=cfgit[...] cfgit==<version> mcp`: a `cfgit` script and `cfg mcp`
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]
    assert scripts["cfgit"] == scripts["cfg"]
    package = _server()["packages"][0]
    assert package["identifier"] == "cfgit"
    assert [a["value"] for a in package["packageArguments"]] == ["mcp"]
    assert _parser().parse_args(["mcp"]).cmd == "mcp"
    assert len(_server()["description"]) <= 100
