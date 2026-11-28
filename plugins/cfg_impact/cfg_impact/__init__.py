# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Deprecated: impact analysis now ships in cfgit itself as `cfg.impact`.

This package only keeps old `cfg_impact...` imports working: each module name below is an
alias of the real `cfg.impact` module (same object, so monkeypatching either one works).
Uninstall it and import from `cfg.impact` instead.
"""
import importlib
import sys
import warnings

from cfg.impact.overview import deterministic_overview, format_impact, overview, overview_with_optional_llm

warnings.warn(
    "cfgit-impact is deprecated: impact is built into cfgit>=0.6 as cfg.impact. "
    "`pip uninstall cfgit-impact` and import from cfg.impact.",
    DeprecationWarning,
    stacklevel=2,
)

for _name in (
    "overview",
    "code_refs",
    "providers",
    "providers.base",
    "providers.claude",
    "providers.factory",
    "providers.gemini",
    "providers.openai_provider",
):
    sys.modules[f"{__name__}.{_name}"] = importlib.import_module(f"cfg.impact.{_name}")

__all__ = ["deterministic_overview", "format_impact", "overview", "overview_with_optional_llm"]
