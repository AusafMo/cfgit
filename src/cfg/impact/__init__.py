# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""System impact: what a change touches (records that reference it, code that reads it) and
opt-in LLM narration. Stdlib only; provider code loads only when narration is asked for.

Import from the submodules (`cfg.impact.overview`, `cfg.impact.code_refs`); this package
re-exports nothing, so `cfg.impact.overview` is always the module, not the function.
"""
