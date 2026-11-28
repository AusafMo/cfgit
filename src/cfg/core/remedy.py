# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Self-teaching remedies for cfgit outcomes.

Every terminal state and every refused/errored operation maps to a `Next`: a plain-language
explanation plus the exact next command(s) to run. One table, rendered three ways — human prose
in the CLI and UI, structured JSON for agents and scripts — so the guidance lives at the moment
of the outcome, not only in a doc read once at session start.

This module is pure: it imports nothing from adapters, the engine, or any interface. It reasons
over strings (state, error class name, message) so it can be unit-tested in isolation and
attached by both the CLI ladder and the shared `envelope()` without an import cycle.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Next:
    """The next action for an outcome. `commands` may contain `{record}` placeholders."""

    why: str
    remedy: str
    commands: tuple[str, ...] = ()
    docs: str | None = None

    def substitute(self, record: str | None, *, env: str | None = None, from_env: str | None = None) -> "Next":
        """Fill `{record}` / `{from_env}`, and name `env` on every cfg command that does not
        pick its own, so a remedy runs where the problem is (e.g. prod after a promote)."""
        token = record or "<collection:id>"
        commands = []
        for cmd in self.commands:
            cmd = cmd.replace("{record}", token).replace("{from_env}", from_env or "<from-env>")
            if env and cmd.startswith("cfg ") and "--env" not in cmd:
                cmd = f"cfg --env {env} {cmd[4:]}"
            # zsh expands a bare `=word`, so refs are quoted to paste into any shell
            cmd = " ".join(f"'{tok}'" if tok.startswith("=") else tok for tok in cmd.split(" "))
            commands.append(cmd)
        return Next(why=self.why, remedy=self.remedy, commands=tuple(commands), docs=self.docs)

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"why": self.why, "remedy": self.remedy, "commands": list(self.commands)}
        actions = [a for a in (as_tool_call(cmd) for cmd in self.commands) if a is not None]
        if actions:
            out["actions"] = actions  # the same commands as MCP tool calls
        if self.docs:
            out["docs"] = self.docs
        return out


# positional arguments of each verb, in order (what `cfg <verb> a b c` means as tool params)
_POSITIONAL = {
    "diff": ("record", "a", "b"),
    "impact": ("record", "a", "b"),
    "show": ("record", "ref"),
    "restore": ("record", "ref"),
    "adopt": ("record",),
    "log": ("record",),
    "status": ("record",),
    "doctor": ("record",),
    "export": ("record",),
    "import": ("record",),
    "rm": ("record",),
    "add": ("record",),
    "set": ("record",),
    "tag": ("name",),
}
_FLAG_PARAMS = {"-m": "message", "--message": "message", "--limit": "limit", "-n": "limit",
                "--ref": "ref", "--since": "since"}
_BOOL_FLAGS = {"--discard-drift": "discard_drift", "--force": "force", "--dry-run": "dry_run",
               "--all": "all_records", "--allow-type-change": "allow_type_change"}


def as_tool_call(command: str) -> dict[str, Any] | None:
    """`cfg --env prod restore x:y =HEAD --discard-drift -m 'why'` ->
    {"tool": "cfg_restore", "args": {"env": "prod", "record": "x:y", "ref": "=HEAD",
    "discard_drift": True, "message": "why"}}. None when the command has a placeholder
    (`<...>`) or a verb/flag with no MCP equivalent, so an action is always runnable as is."""
    import shlex

    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    if not tokens or tokens[0] != "cfg" or any("<" in t and ">" in t for t in tokens):
        return None
    args: dict[str, Any] = {}
    rest = tokens[1:]
    while rest and rest[0] == "--env" and len(rest) > 1:
        args["env"] = rest[1]
        rest = rest[2:]
    if not rest or rest[0] not in _POSITIONAL:
        return None
    verb, rest = rest[0], rest[1:]
    positional: list[str] = []
    i = 0
    while i < len(rest):
        token = rest[i]
        if token in _BOOL_FLAGS:
            args[_BOOL_FLAGS[token]] = True
        elif token in _FLAG_PARAMS and i + 1 < len(rest):
            value: Any = rest[i + 1]
            args[_FLAG_PARAMS[token]] = int(value) if _FLAG_PARAMS[token] == "limit" and value.isdigit() else value
            i += 1
        elif token.startswith("-"):
            return None  # a CLI-only flag (e.g. doctor --status): no faithful tool call
        else:
            positional.append(token)
        i += 1
    names = _POSITIONAL[verb]
    if len(positional) > len(names):
        return None
    args.update(zip(names, positional))
    action: dict[str, Any] = {"tool": f"cfg_{verb}", "args": args}
    if verb in _WRITE_VERBS:
        # a remedy that writes is a suggestion: preview it (dry_run) and confirm with the user,
        # above all in a production env, before running it
        action["writes"] = True
    return action


_WRITE_VERBS = {"adopt", "restore", "import", "rm", "add", "set", "tag"}


# --- terminal states (a commit/adopt/restore returned this in `data["state"]`) -------------
#
# Only states where the operator plausibly needs to DO something get an entry. Pure-success
# states (committed, adopted, imported, restored, tagged, merged, switched, clean, ready,
# unchanged, deleted, exists) intentionally have no remedy — `next_for` returns None and
# surfaces stay quiet.

_STATE_REMEDIES: dict[str, Next] = {
    "changed_outside_cfgit": Next(
        why="The live record differs from what cfgit last recorded: something wrote it outside cfgit.",
        remedy="Look at the drift. Keep it with adopt, or throw it away with restore --discard-drift (the discarded doc stays in history). Then retry.",
        commands=(
            "cfg diff {record} =HEAD =live",
            "cfg adopt {record} -m 'adopt out-of-band change'",
            "cfg restore {record} =HEAD --discard-drift -m 'discard drift'",
        ),
        docs="SKILL.md#reconcile-drift",
    ),
    "noop": Next(
        why="The document you committed is identical to the current version, so nothing changed.",
        remedy="If you expected a change, check your input; otherwise there is nothing to do.",
        commands=("cfg diff {record} =HEAD =live",),
    ),
    "blocked": Next(
        why="A batch was refused before any write: at least one target drifted, is missing, or tripped the secret policy. Nothing was applied.",
        remedy="Inspect the `blocked` (or `failed`) list. For each drifted record either keep the change (adopt) or discard it (restore =HEAD --discard-drift), fix missing targets, then rerun the same command.",
        commands=("cfg status", "cfg diff {record} =HEAD =live", "cfg adopt {record} -m 'adopt drift before batch'", "cfg restore {record} =HEAD --discard-drift -m 'discard drift before batch'"),
        docs="SKILL.md#reconcile-drift",
    ),
    "partial": Next(
        why="A batch started writing and then hit an error partway: some records were applied, some were not.",
        remedy="Inspect `results`/`failed`/`pending`, then rerun the same command; already-applied records are no-ops.",
        commands=("cfg status",),
    ),
    "missing": Next(
        why="No live record exists for this id in this environment.",
        remedy="Check the collection and id are right and you are on the intended --env; import it if it should be tracked.",
        commands=("cfg status {record}", "cfg import {record} -m 'start tracking'"),
    ),
    "stale_base": Next(
        why="Another write landed on this record after your change was computed from it, so applying yours would have undone theirs. Nothing was written.",
        remedy="cfg set / edit / promote: rerun the same command; it recomputes from the current version. A full-document commit: re-read the record (cfg show {record} =live), re-apply your edit to that doc, and commit again with its oid as expected_live_oid.",
        commands=("cfg log {record} --limit 3", "cfg show {record} =live"),
    ),
    "blocked_by_references": Next(
        why="Other records mention this id, so deleting it could leave them pointing at nothing. Nothing was deleted.",
        remedy="Update the records (and code) listed under impact.affected_records first, or rerun with --force (force=true) if the references are stale.",
        commands=("cfg impact {record}",),
    ),
    "new": Next(
        why="This record exists live but cfgit is not tracking it yet (no history).",
        remedy="Import it to start versioning.",
        commands=("cfg import {record} -m 'start tracking'",),
    ),
    "not_found": Next(
        why="cfgit could not find what you asked for (record, ref, or tag).",
        remedy="Confirm the id/ref, or list history to find a valid one.",
        commands=("cfg log {record}",),
    ),
    "stale": Next(
        why="This PR no longer matches what it would change: main moved after the record was committed on the branch (often because drift was adopted), or the branch got new commits after the PR was opened. Nothing was merged.",
        remedy="Re-apply the change on top of current main: read the record from main (show =live), commit your edited doc to the branch again, then open a new PR (close this one) and merge that.",
        commands=("cfg show {record} =live", "cfg pr list"),
        docs="SKILL.md",
    ),
    "would_commit": Next(
        why="Dry run: this is the field-level delta cfgit would write. Nothing was written.",
        remedy="Rerun the same command without --dry-run (dry_run=false) to apply.",
        commands=(),
    ),
    "fields_removed": Next(
        why="Commit replaces the whole document, and this one leaves out fields live has, so they would be deleted. Nothing was written.",
        remedy="Send the full document (show =live, edit, commit), use set for a partial edit, or pass allow_remove_fields=true if deleting those fields is intended.",
        commands=("cfg show {record} =live",),
    ),
    "source_drifted": Next(
        why="The source record was changed outside cfgit, so its live doc is not a recorded version. Promoting it would ship an unreviewed change. Nothing was written.",
        remedy="Adopt the change in the source env first (then promote), or promote a recorded version with --ref @<seq> / =HEAD.",
        commands=("cfg --env {from_env} diff {record} =HEAD =live", "cfg --env {from_env} adopt {record} -m 'adopt before promote'"),
    ),
    "dry_run": Next(
        why="Dry run: this is what would change. Nothing was written.",
        remedy="Rerun without --dry-run to apply.",
        commands=(),
    ),
}


# --- error classes (an exception flowed through envelope()/the CLI ladder) ------------------
#
# Keyed by the exception class name the handlers already discriminate on. Some (identity,
# permission) are refined further by message substring in `_error_remedy`.

_STALE_REMEDY = Next(
    why="The record moved between cfgit reading it and writing it (a concurrent commit or an out-of-band write).",
    remedy="Adopt the current live state, then retry your operation.",
    commands=("cfg diff {record} =HEAD =live", "cfg adopt {record} -m 'adopt out-of-band change'"),
    docs="SKILL.md#reconcile-drift",
)

_ERROR_REMEDIES: dict[str, Next] = {
    "StaleHead": _STALE_REMEDY,
    "StaleLive": _STALE_REMEDY,
    "AmbiguousConfig": Next(
        why="cfgit found history for this database under a different env name than the one you used, or more than one live record matched an id.",
        remedy="Re-run with the env name that originally wrote the history, or fix .cfg.toml so this database always uses one stable env name / a unique id_field.",
        commands=("cfg --env <original-env> log {record}",),
        docs="CONFIGURATION.md",
    ),
    "AtomicityUnavailable": Next(
        why="The backend cannot make this mutation atomically (runtime and cfgit history are not co-located on a transactional deployment).",
        remedy="Point runtime and history at the same transactional cluster (Mongo replica set / one Postgres host), then retry.",
        commands=("cfg doctor --status",),
        docs="ADAPTERS.md",
    ),
    "CommitOutcomeUnknown": Next(
        why="The database lost the commit acknowledgement and cfgit could not read back whether the write landed (the connection or the store went away mid-commit).",
        remedy="Check history for the record: if the seq in data.records is there, the write landed; if not, nothing changed and the same command is safe to rerun (a blind rerun of a write that did land is refused as changed_outside_cfgit, never applied twice).",
        commands=("cfg log {record} --limit 3", "cfg status {record}"),
    ),
    "NoSuchConfig": Next(
        why="cfgit needed a live record (or a valid ref) and could not find one.",
        remedy="Check the collection/id and --env; for a bad ref, list history to find a valid seq or tag.",
        commands=("cfg status {record}", "cfg log {record}"),
    ),
    "SecretBlocked": Next(
        why="The document contains secret-like content and the secret policy refused to store it in history.",
        remedy="Run doctor for paste-ready secret_fields to strip it from history, or rerun with --allow-secret if the value must stay in the record.",
        commands=("cfg doctor",),
        docs="CONFIGURATION.md",
    ),
    "TypeChangeBlocked": Next(
        why="The write would replace a live datetime/decimal/ObjectId with another type (usually an ISO string from a JSON round-trip). Hashes treat them as equal, so the change would be invisible.",
        remedy='Send those values as Extended JSON ({"$date": "..."}, {"$numberDecimal": "..."}, {"$oid": "..."}); `cfg show <record> =live` returns the doc in that form. Rerun with --allow-type-change only if the type change is intended.',
        commands=("cfg show {record} =live",),
        docs="USAGE.md",
    ),
    "ValidationFailed": Next(
        why="The collection's validator rejected the document, so nothing was written.",
        remedy="Fix the listed problems in the document and retry; use --no-validate only for an emergency (it is recorded in history).",
        commands=("cfg doctor {record}",),
        docs="CONFIGURATION.md",
    ),
    "BranchingDisabled": Next(
        why="This command needs branching, which is not enabled for this project/env.",
        remedy="Enable branching in .cfg.toml, or run the operation on the main branch.",
        commands=(),
        docs="CONFIGURATION.md",
    ),
}

# PermissionDenied / IdentityError are message-refined. Keyed by a substring of the message.
_IDENTITY_REMEDIES: tuple[tuple[str, Next], ...] = (
    (
        "does not match verified identity",
        Next(
            why="You passed --author, but this env verifies identity from a token / DB principal, so a self-asserted author is not accepted.",
            remedy="Drop --author; let cfgit read your verified identity (CFGIT_IDENTITY_TOKEN or your DB credential).",
            commands=("cfg whoami",),
            docs="IDENTITY_AND_ATTRIBUTION.md",
        ),
    ),
    (
        "",  # default IdentityError: could not verify the caller
        Next(
            why="This env requires a verified identity and cfgit could not prove who you are.",
            remedy="Provide the full identity token (not the short fingerprint) in the configured env var, e.g. CFGIT_IDENTITY_TOKEN, or set up your DB principal, then retry.",
            commands=("cfg whoami",),
            docs="IDENTITY_AND_ATTRIBUTION.md",
        ),
    ),
)

_PERMISSION_REMEDIES: tuple[tuple[str, Next], ...] = (
    (
        "identity required",
        Next(
            why="This env verifies identity before it lets you write, and yours is not verified.",
            remedy="Provide a verified identity (CFGIT_IDENTITY_TOKEN or DB principal), then retry.",
            commands=("cfg whoami",),
            docs="IDENTITY_AND_ATTRIBUTION.md",
        ),
    ),
    (
        "admin permission required",
        Next(
            why="This action is admin-only in this env and your identity is not an admin.",
            remedy="Ask an admin to run it, or add your author to [env.<name>.permissions] admins in .cfg.toml.",
            commands=("cfg whoami",),
            docs="IDENTITY_AND_ATTRIBUTION.md",
        ),
    ),
    (
        "writer permission required",
        Next(
            why="This env is restricted and your identity is not in the writers/admins list.",
            remedy="Ask an admin to grant you writer access, or add your author to [env.<name>.permissions] writers in .cfg.toml.",
            commands=("cfg whoami",),
            docs="IDENTITY_AND_ATTRIBUTION.md",
        ),
    ),
)


def _error_remedy(error_class: str | None, message: str | None) -> Next | None:
    if error_class == "IdentityError":
        return _match_message(_IDENTITY_REMEDIES, message)
    if error_class == "PermissionDenied":
        return _match_message(_PERMISSION_REMEDIES, message)
    if error_class:
        return _ERROR_REMEDIES.get(error_class)
    return None


def _match_message(table: tuple[tuple[str, Next], ...], message: str | None) -> Next | None:
    text = (message or "").lower()
    fallback: Next | None = None
    for needle, nxt in table:
        if needle == "":
            fallback = nxt
            continue
        if needle.lower() in text:
            return nxt
    return fallback


def next_for(
    *,
    status: str | None = None,
    code: int | None = None,
    state: str | None = None,
    error_class: str | None = None,
    record: str | None = None,
    message: str | None = None,
    env: str | None = None,
    from_env: str | None = None,
) -> Next | None:
    """Resolve the remedy for an outcome, with `{record}` substituted. Returns None when the
    outcome needs no guidance (clean success, or an unknown state)."""
    nxt: Next | None = None
    if error_class:
        nxt = _error_remedy(error_class, message)
    if nxt is None and state:
        nxt = _STATE_REMEDIES.get(state)
    if nxt is None:
        return None
    return nxt.substitute(record, env=env, from_env=from_env)


def render_text(nxt: Next, width: int = 80) -> str:
    """Human prose for the CLI/UI: why → remedy → copy-paste commands. Prose wraps at word
    boundaries (a terminal would otherwise break mid-word, e.g. `--discard-` / `drift`);
    commands never wrap, so they stay copy-pasteable."""
    import textwrap

    def wrap(text: str, first: str, rest: str) -> list[str]:
        return textwrap.wrap(text, width=width, initial_indent=first, subsequent_indent=rest,
                             break_long_words=False, break_on_hyphens=False) or [first.rstrip()]

    lines = [*wrap(nxt.why, "", ""), *wrap(nxt.remedy, "→ ", "  ")]
    if nxt.commands:
        lines.append("  Try:")
        lines.extend(f"    {cmd}" for cmd in nxt.commands)
    if nxt.docs:
        lines.append(f"  Docs: {nxt.docs}")
    return "\n".join(lines)


# --- awareness: the wrong-mode trap ---------------------------------------------------------


def open_mode_on_guarded_env(*, needs_approval: bool, identity_mode: str) -> bool:
    """True when a prod-shaped env (needs_approval) is still in unverified `open` identity mode,
    so writes succeed silently and unaudited (authenticated:false)."""
    return bool(needs_approval) and identity_mode == "open"


OPEN_MODE_WARNING = (
    "this env has needs_approval=true but identity.mode=\"open\": writes succeed UNAUDITED "
    "(authenticated:false). Set [env.<name>.identity] mode=\"authenticated\" and provision "
    "CFGIT_IDENTITY_TOKEN (or a DB principal) so history records who authorized each write."
)
