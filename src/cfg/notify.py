# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Post-write notifications (`[env.<name>.notify]`): a generic JSON webhook and/or a Slack
incoming webhook. Stdlib only. Best effort: a failure is reported on stderr and never fails
or rolls back the write that triggered it."""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Callable
from urllib import request

from cfg.core.config import NotifyConfig

TIMEOUT_SECONDS = 5
_SLACK_MAX_RECORDS = 10


def make_notifier(cfg: NotifyConfig) -> Callable[[dict[str, Any]], None]:
    def notify(event: dict[str, Any]) -> None:
        payload = _jsonable(event)
        if cfg.webhook:
            _post(cfg.webhook, payload, "webhook")
        if cfg.slack_webhook:
            _post(cfg.slack_webhook, {"text": slack_text(payload)}, "slack_webhook")

    return notify


def slack_text(event: dict[str, Any]) -> str:
    records = event.get("records") or []
    head = f"*[{event['env']}]* {event['author']} — {event['op']} of {event['count']} record(s): {event.get('message') or ''}"
    lines = [head.rstrip(": ")]
    for rec in records[:_SLACK_MAX_RECORDS]:
        paths = ", ".join(rec.get("changed_paths") or []) or "no field changes"
        lines.append(f"• `{rec['record']}` @{rec['seq']}: {paths}")
    if len(records) > _SLACK_MAX_RECORDS:
        lines.append(f"…and {len(records) - _SLACK_MAX_RECORDS} more")
    return "\n".join(lines)


def _post(raw_url: str, body: dict[str, Any], label: str) -> None:
    url = _resolve(raw_url)
    if not url:
        print(f"cfgit: notify {label} skipped: {raw_url} is not set", file=sys.stderr)
        return
    data = json.dumps(body).encode("utf-8")
    req = request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:  # noqa: S310 - configured URL
            resp.read()
    except Exception as exc:  # noqa: BLE001
        print(f"cfgit: notify {label} failed ({exc.__class__.__name__}: {exc}); the write itself succeeded",
              file=sys.stderr)


def _resolve(raw: str) -> str | None:
    if raw.startswith("env:"):
        return os.environ.get(raw[4:]) or None
    return raw


def _jsonable(value: Any) -> Any:
    from cfg.interfaces.actions import to_json

    return to_json(value)
