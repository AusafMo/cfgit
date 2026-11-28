# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Claude provider for impact narration."""
from __future__ import annotations

import os
from typing import Any

from cfg.impact.providers.base import BaseImpactProvider, post_json

CLAUDE_API_BASE = "https://api.anthropic.com/v1"
ANTHROPIC_VERSION = "2023-06-01"


class ClaudeProvider(BaseImpactProvider):
    def __init__(self, api_key: str | None = None, model: str | None = None, **kwargs: Any):
        super().__init__(api_key=api_key or os.getenv("ANTHROPIC_API_KEY", ""), model=model, **kwargs)

    @property
    def provider_name(self) -> str:
        return "claude"

    @property
    def default_model(self) -> str:
        return os.getenv("CFGIT_CLAUDE_MODEL", "claude-sonnet-5-5")

    def complete(self, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        formatted, system_prompt = _format_messages(messages)
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": formatted,
            "max_tokens": kwargs.get("max_tokens", 900),
        }
        if system_prompt:
            payload["system"] = system_prompt
        if kwargs.get("temperature") is not None:
            payload["temperature"] = kwargs["temperature"]

        headers = {"x-api-key": self.api_key, "anthropic-version": ANTHROPIC_VERSION}
        data = post_json(f"{CLAUDE_API_BASE}/messages", payload, headers,
                         provider="claude", model=self.model, label="Anthropic")
        content = "".join(
            block.get("text", "")
            for block in data.get("content", [])
            if block.get("type") == "text"
        )
        return {
            "content": content,
            "usage": data.get("usage") or {},
            "model": data.get("model") or self.model,
            "stop_reason": data.get("stop_reason"),
        }


def _format_messages(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str | None]:
    formatted: list[dict[str, Any]] = []
    system_prompt = None
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content", "")
        if role == "system":
            system_prompt = content
            continue
        formatted.append({"role": "assistant" if role == "assistant" else "user", "content": content})
    return formatted, system_prompt
