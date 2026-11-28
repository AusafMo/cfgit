# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""OpenAI provider for impact narration."""
from __future__ import annotations

import os
from typing import Any

from cfg.impact.providers.base import BaseImpactProvider, post_json

OPENAI_API_BASE = "https://api.openai.com/v1"


class OpenAIProvider(BaseImpactProvider):
    def __init__(self, api_key: str | None = None, model: str | None = None, **kwargs: Any):
        super().__init__(api_key=api_key or os.getenv("OPENAI_API_KEY", ""), model=model, **kwargs)

    @property
    def provider_name(self) -> str:
        return "openai"

    @property
    def default_model(self) -> str:
        return os.getenv("CFGIT_OPENAI_MODEL", "gpt-4o-mini")

    def complete(self, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"model": self.model, "messages": messages}
        if self.model.startswith(("o1", "o3")):
            if kwargs.get("max_tokens") is not None:
                payload["max_completion_tokens"] = kwargs["max_tokens"]
        else:
            if kwargs.get("temperature") is not None:
                payload["temperature"] = kwargs["temperature"]
            if kwargs.get("max_tokens") is not None:
                payload["max_tokens"] = kwargs["max_tokens"]

        data = post_json(f"{OPENAI_API_BASE}/chat/completions", payload,
                         {"Authorization": f"Bearer {self.api_key}"},
                         provider="openai", model=self.model, label="OpenAI")
        choice = (data.get("choices") or [{}])[0]
        return {
            "content": ((choice.get("message") or {}).get("content") or ""),
            "usage": data.get("usage") or {},
            "model": data.get("model") or self.model,
            "stop_reason": choice.get("finish_reason"),
        }
