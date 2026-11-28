# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Impact is part of core (0.6): stdlib provider HTTP, text rendering, the cfg_impact shim."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any
import warnings

import pytest

from cfg.core.config import CollectionConfig
from cfg.impact import overview as overview_mod
from cfg.impact.providers import claude, gemini, openai_provider
from cfg.impact.providers.base import ProviderAuthError, ProviderError, ProviderRateLimitError
from cfg.impact.providers.factory import ImpactProviderFactory
from cfg.interfaces import actions

from tests.test_impact_boundary import _impact_engine
from tests.test_record_lifecycle import _engine

ROOT = Path(__file__).resolve().parent.parent


class _FakeProvider:
    """Local HTTP server answering every POST with a queued (status, body) pair."""

    def __init__(self) -> None:
        self.replies: list[tuple[int, dict[str, Any] | str]] = []
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers["Content-Length"]))
                outer.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "json": json.loads(body)})
                status, reply = outer.replies.pop(0)
                raw = reply if isinstance(reply, str) else json.dumps(reply)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(raw.encode())

            def log_message(self, *args: Any) -> None:
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def fake(monkeypatch: pytest.MonkeyPatch):
    server = _FakeProvider()
    monkeypatch.setattr(claude, "CLAUDE_API_BASE", server.url)
    monkeypatch.setattr(openai_provider, "OPENAI_API_BASE", server.url)
    monkeypatch.setattr(gemini, "GEMINI_API_BASE", server.url)
    yield server
    server.close()


MESSAGES = [{"role": "system", "content": "be terse"}, {"role": "user", "content": "hi"}]


def test_each_provider_round_trips_over_stdlib_http(fake: _FakeProvider) -> None:
    fake.replies = [
        (200, {"content": [{"type": "text", "text": "claude says"}], "model": "m1", "usage": {"input_tokens": 3}}),
        (200, {"choices": [{"message": {"content": "openai says"}, "finish_reason": "stop"}], "model": "m2"}),
        (200, {"candidates": [{"content": {"parts": [{"text": "gemini says"}]}, "finishReason": "STOP"}],
               "usageMetadata": {"promptTokenCount": 5}}),
    ]
    out = [ImpactProviderFactory.create_provider(name, api_key="k").complete(MESSAGES, max_tokens=50)
           for name in ("claude", "openai", "gemini")]
    assert [o["content"] for o in out] == ["claude says", "openai says", "gemini says"]
    claude_req, openai_req, gemini_req = fake.requests
    assert claude_req["path"] == "/messages" and claude_req["headers"]["x-api-key"] == "k"
    assert claude_req["json"]["system"] == "be terse"
    assert openai_req["path"] == "/chat/completions" and openai_req["headers"]["authorization"] == "Bearer k"
    assert gemini_req["path"].endswith(":generateContent") and gemini_req["headers"]["x-goog-api-key"] == "k"
    assert out[2]["usage"]["input_tokens"] == 5


@pytest.mark.parametrize(
    ("provider", "status", "error"),
    [
        ("claude", 401, ProviderAuthError),
        ("openai", 429, ProviderRateLimitError),
        ("gemini", 403, ProviderAuthError),
        ("claude", 500, ProviderError),
    ],
)
def test_provider_http_errors_map_to_typed_errors(fake: _FakeProvider, provider: str, status: int, error: type) -> None:
    fake.replies = [(status, {"error": "nope"})]
    with pytest.raises(error) as excinfo:
        ImpactProviderFactory.create_provider(provider, api_key="k").complete(MESSAGES)
    if status == 500:
        assert "(500)" in str(excinfo.value) and "nope" in str(excinfo.value)


def test_gemini_invalid_key_400_is_an_auth_error(fake: _FakeProvider) -> None:
    fake.replies = [(400, {"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.",
                                     "status": "INVALID_ARGUMENT", "details": [{"reason": "API_KEY_INVALID"}]}})]
    with pytest.raises(ProviderAuthError):
        ImpactProviderFactory.create_provider("gemini", api_key="bad").complete(MESSAGES)
    fake.replies = [(400, {"error": {"message": "bad request: contents is empty"}})]
    with pytest.raises(ProviderError) as excinfo:
        ImpactProviderFactory.create_provider("gemini", api_key="k").complete(MESSAGES)
    assert not isinstance(excinfo.value, ProviderAuthError)


def test_provider_invalid_json_and_unreachable_host_raise_provider_error(fake: _FakeProvider, monkeypatch) -> None:
    fake.replies = [(200, "not json")]
    with pytest.raises(ProviderError, match="invalid JSON"):
        ImpactProviderFactory.create_provider("openai", api_key="k").complete(MESSAGES)
    monkeypatch.setattr(openai_provider, "OPENAI_API_BASE", "http://127.0.0.1:9")
    with pytest.raises(ProviderError, match="request failed"):
        ImpactProviderFactory.create_provider("openai", api_key="k").complete(MESSAGES)


def test_llm_overview_end_to_end_also_from_inside_a_running_event_loop(fake: _FakeProvider, monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    narration = {"summary": "turns alpha up", "behavior_change": "more", "blast_radius": "none",
                 "risk_level": "low", "rollback_note": "restore", "unknowns": []}
    fake.replies = [(200, {"choices": [{"message": {"content": json.dumps(narration)}}], "model": "m"})] * 2
    engine = _impact_engine(share_with_ai=("demo:alpha",))
    report = overview_mod.overview(engine, "demo:alpha", use_llm=True)
    assert report["llm"]["enabled"] and report["llm"]["overview"]["summary"] == "turns alpha up"
    assert "turns alpha up" in overview_mod.format_impact(report)

    async def from_loop() -> dict[str, Any]:  # the old asyncio.run() wrapper broke here
        return await overview_mod.overview_with_optional_llm(engine, "demo:alpha", use_llm=True)

    assert asyncio.run(from_loop())["llm"]["provider"] == "openai"


def test_impact_text_lists_code_hits_relative_to_config_and_missing_roots(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "flags.py").write_text('x = 1\nif is_on("router"):\n    pass\n')
    coll = CollectionConfig(name="demo", id_field="id",
                            code_refs={"roots": ["app", "nope"], "pattern": r'is_on\("{id}"\)'})
    engine, _ = _engine(collection=coll, records={("demo", "router"): {"id": "router", "v": 1},
                                                  ("demo", "user"): {"id": "user", "next": "router"}})
    engine.config = replace(engine.config, path=tmp_path / ".cfg.toml")
    engine.import_records(None, message="seed")
    data, _ = actions.impact(engine, "demo:router")
    text = data["text"]
    assert "app/flags.py:2  if is_on(\"router\"):" in text
    assert "referenced by:\n  demo:user" in text
    assert f"code_refs root not found: {tmp_path / 'nope'}" in text
    assert "root(s) not found" in data["summary"]


def test_cli_prints_impact_as_text_for_humans(capsys) -> None:
    from cfg.cli import main as cli

    cli._emit({"record": "demo:x", "changes": [], "text": "demo:x  =HEAD -> =live  risk: low"}, json_mode=False)
    assert capsys.readouterr().out.strip() == "demo:x  =HEAD -> =live  risk: low"


def test_rm_reference_check_runs_on_plain_core() -> None:
    engine, adapter = _engine(records={("demo", "router"): {"id": "router"}, ("demo", "u"): {"id": "u", "x": "router"}})
    engine.import_records(None, message="seed")
    result, _ = actions.rm(engine, "demo:router", message="x")
    assert result["state"] == "blocked_by_references"
    assert result["impact"]["affected_records"][0]["record_id"] == "u"


def test_deterministic_impact_never_loads_provider_code() -> None:
    code = (
        "import sys, cfg.impact, cfg.interfaces.actions\n"
        "assert not [m for m in sys.modules if m.startswith('cfg.impact.providers')], sys.modules.keys()\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=ROOT)


def test_legacy_cfg_impact_imports_alias_the_core_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "plugins" / "cfg_impact"))
    for name in [m for m in sys.modules if m == "cfg_impact" or m.startswith("cfg_impact.")]:
        monkeypatch.delitem(sys.modules, name)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        from cfg_impact.overview import overview, references
        from cfg_impact.providers.factory import ImpactProviderFactory as LegacyFactory
    assert any(issubclass(w.category, DeprecationWarning) for w in caught)
    assert overview is overview_mod.overview and references is overview_mod.references
    assert LegacyFactory is ImpactProviderFactory
    assert sys.modules["cfg_impact.code_refs"] is sys.modules["cfg.impact.code_refs"]


def test_cli_prints_write_results_as_text_not_json(capsys) -> None:
    from cfg.cli import main as cli

    cli._emit({"state": "committed", "seq": 2, "oid": "a855f8f43e5f" * 4,
               "warnings": [{"path": "starts", "warning": "looks like a date"}]},
              json_mode=False, record="agent_configs:planner")
    out = capsys.readouterr().out
    assert out.startswith("agent_configs:planner: committed @2  a855f8f43e5f")
    assert "warning: starts: looks like a date" in out and "{" not in out
    cli._emit({"atomic": True, "reason": "ok"}, json_mode=False)
    assert capsys.readouterr().out == "atomic: True\nreason: ok\n"


def test_plugin_skill_copy_matches_the_canonical_skill() -> None:
    # plugins/cfgit is what Claude Code and Codex install; its skill must not drift from skills/cfgit
    canonical = (ROOT / "skills" / "cfgit" / "SKILL.md").read_text(encoding="utf-8")
    shipped = (ROOT / "plugins" / "cfgit" / "skills" / "cfgit" / "SKILL.md").read_text(encoding="utf-8")
    assert shipped == canonical, "copy skills/cfgit/SKILL.md to plugins/cfgit/skills/cfgit/SKILL.md"
