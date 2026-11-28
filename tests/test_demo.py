# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""`cfg demo` end to end on embedded Postgres (skipped where pgserver has no wheel)."""
from __future__ import annotations

import os

import pytest

pytest.importorskip("pgserver")
pytest.importorskip("psycopg")

from cfg import demo  # noqa: E402


def test_demo_plays_the_whole_story_and_cleans_up(capsys, monkeypatch, tmp_path) -> None:
    elsewhere = tmp_path / "someone-elses.cfg.toml"
    elsewhere.write_text("this is not a cfgit config", encoding="utf-8")
    monkeypatch.setenv("CFG_CONFIG", str(elsewhere))  # the demo must never use the caller's config
    monkeypatch.setenv("CFG_ENV", "prod")
    before = set(os.listdir(demo.tempfile.gettempdir()))

    assert demo.run(pace=0.0) == 0

    out = capsys.readouterr()
    text = out.out + out.err
    for expected in (
        "agent_configs:planner imported",
        "agent_configs:planner: committed @2",
        "agent_configs:planner changed_outside_cfgit",
        "The live record differs from what cfgit last recorded",
        'before: "gpt-4.1"',
        "agent_configs:planner: adopted @3",
        "feature_flags:new_checkout: restored @2",
        "agent_configs:planner: restored @5",
    ):
        assert expected in text, expected
    assert os.environ["CFG_CONFIG"] == str(elsewhere) and os.environ["CFG_ENV"] == "prod"  # restored
    leftovers = {d for d in set(os.listdir(demo.tempfile.gettempdir())) - before if d.startswith("cfgit-demo")}
    assert not leftovers


def test_demo_stop_reports_honestly_when_nothing_runs(capsys, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(demo, "KEEP_DIR", tmp_path / "none")
    monkeypatch.setattr(demo.shutil, "which", lambda name: None)
    assert demo.stop() == 0
    assert "nothing was running" in capsys.readouterr().out
