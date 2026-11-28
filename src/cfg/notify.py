# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Post-write notifications (`[env.<name>.notify]`): a generic JSON webhook and/or a Slack
incoming webhook. Stdlib only. Best effort: a failure is reported on stderr and never fails
or rolls back the write that triggered it."""
from __future__ import annotations

from datetime import datetime, timezone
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
            _post(cfg.slack_webhook, slack_message(payload), "slack_webhook")

    return notify


# op -> (verb, preposition before the env)
_OP_WORDS = {
    "commit": ("updated", "in"),
    "promote": ("promoted", "to"),
    "add": ("created", "in"),
    "delete": ("deleted", "from"),
    "restore": ("restored", "in"),
    "merge": ("merged", "into"),
}
_MAX_PATHS = 8


def slack_message(event: dict[str, Any]) -> dict[str, Any]:
    """A Slack Block Kit message for a change event: a header naming what happened, who did
    it and why, then the record(s), changed fields and (for a promote) the source env.
    `text` is the plain fallback Slack shows in notifications."""
    records = event.get("records") or []
    verb, prep = _OP_WORDS.get(event["op"], (event["op"], "in"))
    env = event["env"]
    if len(records) == 1:
        subject = records[0]["record_id"]
    else:
        subject = f"{len(records)} records"
    title = f"{subject} {verb} {prep} {env}"

    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": _cap(title, 150), "emoji": False}},
    ]
    byline = f"*{_esc(event['author'])}*"
    if event.get("message"):
        byline += f" · \u201c{_esc(event['message'])}\u201d"
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": _cap(byline, 2000)}]})

    route = f"{_esc(event['from_env'])} \u2192 {_esc(env)}" if event.get("from_env") else None
    if len(records) == 1:
        rec = records[0]
        fields = [_field("Record", f"`{_esc(rec['record'])}` @{rec['seq']}")]
        if event["op"] != "delete":
            fields.append(_field("Changed", _paths(rec.get("changed_paths") or [])))
        if route:
            fields.append(_field("From", route))
        blocks.append({"type": "section", "fields": fields})
    else:
        fields = [_field("Records", str(len(records)))]
        if route:
            fields.append(_field("From", route))
        blocks.append({"type": "section", "fields": fields})
        lines = [
            f"\u2022 `{_esc(rec['record'])}` @{rec['seq']}"
            + ("" if event["op"] == "delete" else f" \u2014 {_paths(rec.get('changed_paths') or [])}")
            for rec in records[:_SLACK_MAX_RECORDS]
        ]
        if len(records) > _SLACK_MAX_RECORDS:
            lines.append(f"\u2026and {len(records) - _SLACK_MAX_RECORDS} more")
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": _cap("\n".join(lines), 3000)}})

    footer = "cfgit"
    when = _slack_date(event.get("at"))
    if when:
        footer += f" \u00b7 {when}"
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": footer}]})

    fallback = f"{title} by {event['author']}"
    if event.get("message"):
        fallback += f": {event['message']}"
    return {"text": _cap(fallback, 3000), "blocks": blocks}


def slack_text(event: dict[str, Any]) -> str:
    """Plain-text rendering (the Slack fallback and for logs)."""
    return slack_message(event)["text"]


def _field(label: str, value: str) -> dict[str, str]:
    return {"type": "mrkdwn", "text": _cap(f"*{label}*\n{value}", 2000)}


def _paths(paths: list[str]) -> str:
    if not paths:
        return "no field changes"
    shown = ", ".join(_esc(p) for p in paths[:_MAX_PATHS])
    return shown + (f" +{len(paths) - _MAX_PATHS} more" if len(paths) > _MAX_PATHS else "")


def _esc(value: Any) -> str:
    # Slack mrkdwn control characters
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _cap(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def _slack_date(at: Any) -> str | None:
    """Slack renders <!date^epoch^...|fallback> in each reader's own timezone."""
    if not at:
        return None
    try:
        dt = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return f"<!date^{int(dt.timestamp())}^{{date_short_pretty}} at {{time}}|{dt.isoformat()}>"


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
