# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Lean provider interface for impact narration. Stdlib HTTP only: no SDK or http client
dependency, so narration costs nothing to install."""
from __future__ import annotations

from abc import ABC, abstractmethod
import json
import ssl
from typing import Any
from urllib import error, request

TIMEOUT_SECONDS = 90.0


class BaseImpactProvider(ABC):
    def __init__(self, api_key: str, model: str | None = None, **_: Any):
        if not api_key:
            raise ValueError(f"{self.__class__.__name__} requires an API key")
        self.api_key = api_key
        self.model = model or self.default_model

    @property
    @abstractmethod
    def provider_name(self) -> str:
        ...

    @property
    @abstractmethod
    def default_model(self) -> str:
        ...

    @abstractmethod
    def complete(self, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        ...

    def narrate(self, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        json_dumps = kwargs.get(
            "json_dumps",
            lambda value: json.dumps(value, indent=2, sort_keys=True),
        )
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a senior engineer reviewing a change to a live agent/config control "
                    "plane. The JSON gives you `field_diffs` (the ACTUAL before/after of each changed "
                    "field) and `system` (a compact map of the OTHER live configs: their ids, roles, "
                    "instruction excerpts, tools, and contracts). If `system.scoped` is true, reason "
                    "about the change only against the selected records in `system.configs`; otherwise "
                    "reason about it against the whole system.\n"
                    "Be concrete. Say what the edit actually changes in behavior, quoting or paraphrasing "
                    "the specific rule, threshold, tool, or wording that changed. Then identify which OTHER "
                    "configs in `system` are affected and why (shared contracts, shared tools, hand-offs, "
                    "upstream/downstream roles, overlapping responsibilities), naming the specific "
                    "config_ids. Do NOT say 'impact unknown' when the diff is present, read it. Only list a "
                    "genuine unknown if it truly cannot be inferred from the provided data.\n"
                    "Return terse JSON with keys: summary (one concrete sentence), behavior_change (one "
                    "short sentence), blast_radius (one short sentence naming affected configs), risk_level "
                    "(low|medium|high), rollback_note (one short sentence), unknowns (array of only real "
                    "unknowns). Return raw JSON only; do not wrap it in Markdown or code fences."
                ),
            },
            {"role": "user", "content": json_dumps(payload)},
        ]
        return self.complete(
            messages,
            temperature=kwargs.get("temperature", 0.1),
            max_tokens=kwargs.get("max_tokens", 1100),
        )


class ProviderError(Exception):
    def __init__(self, message: str, provider: str | None = None, model: str | None = None):
        super().__init__(message)
        self.provider = provider
        self.model = model


class ProviderRateLimitError(ProviderError):
    pass


class ProviderAuthError(ProviderError):
    pass


def post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    *,
    provider: str,
    model: str,
    auth_statuses: tuple[int, ...] = (401,),
    label: str,
) -> dict[str, Any]:
    """POST JSON and return the decoded JSON body, mapping failures onto ProviderError types."""
    req = request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=TIMEOUT_SECONDS, context=_ssl_context()) as resp:  # noqa: S310
            body = resp.read()
    except error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")[:500]
        if exc.code in auth_statuses:
            raise ProviderAuthError(f"invalid {label} API key", provider=provider) from exc
        if exc.code == 429:
            raise ProviderRateLimitError(f"{label} rate limit exceeded", provider=provider) from exc
        raise ProviderError(f"{label} API error ({exc.code}): {text}", provider=provider, model=model) from exc
    except error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise ProviderError(
                f"{label}: TLS certificate verification failed ({reason}). Python can't find CA "
                "certificates: run 'Install Certificates.command' (python.org macOS builds) or "
                "pip install certifi.",
                provider=provider,
                model=model,
            ) from exc
        raise ProviderError(f"{label}: request failed ({reason})", provider=provider, model=model) from exc
    except TimeoutError as exc:
        raise ProviderError(f"{label}: no response in {TIMEOUT_SECONDS:.0f}s", provider=provider, model=model) from exc
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ProviderError(f"{label} returned invalid JSON", provider=provider, model=model) from exc
    if not isinstance(data, dict):
        raise ProviderError(f"{label} returned unexpected JSON", provider=provider, model=model)
    return data


def _ssl_context() -> ssl.SSLContext:
    # prefer certifi's bundle when it is installed (it usually is, transitively); otherwise
    # the system store
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())
