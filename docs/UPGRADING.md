# Upgrading

## 0.6.6 → 0.6.7

Nothing to change. Fixed: `secret_fields` and `ignore_paths` now reach into lists of
sub-documents with `[]` (`endpoints[].auth.api_key` is `auth.api_key` in every element of
`endpoints`), the form the secret refusal and `cfg doctor` already printed. Before, such a path
stripped nothing, so pasting it left the record refused. On every write the live value comes back
in each element; a list element is never invented. Paths without `[]` behave as before.

## 0.6.5 → 0.6.6

- The `[mcp]` extra now needs `mcp>=1.10`, the first version with tool titles and behaviour hints.
  `pip install -U 'cfgit[mcp]'` and `uvx` pick it up. `pipx upgrade cfgit` does not upgrade an
  injected `mcp`; run `pipx inject cfgit 'mcp>=1.10,<2'` too. An older `mcp` still starts the
  server, without the hints.
- New: `cfg tag` (and the `cfg_tag` MCP tool) with no name lists the existing tags. With a name it
  behaves as before.
- MCP tools now carry titles and `readOnlyHint` / `destructiveHint` / `idempotentHint` /
  `openWorldHint` annotations, and clearer descriptions. No tool was renamed or removed.

## 0.6.4 → 0.6.5

Nothing to change. New: a `cfgit` command (an alias of `cfg`) and `cfg mcp`, which runs the MCP
server like `cfg-mcp`. cfgit is listed on the MCP Registry as `io.github.AusafMo/cfgit`.

## 0.6.3 → 0.6.4

Nothing to change. Package metadata only: the PyPI Homepage and Documentation links now point
at ausafmo.com.

## 0.6.2 → 0.6.3

Nothing to change. `cfg ui` is redesigned: it opens on an inbox of records changed outside
cfgit, and adopt, discard and restore now preview their impact before you confirm. The API is
unchanged.

## 0.6.1 → 0.6.2

Nothing to change. New: `cfg demo` (`uvx --python 3.12 --from 'cfgit[demo]' cfg demo`), a
zero-setup walkthrough on a throwaway Postgres; see [USAGE.md](USAGE.md#try-it-without-a-database).
A new `demo` extra brings its dependencies.

## 0.6.0 → 0.6.1

- **`cfg impact --llm` needs a provider you chose.** `[connections].ai_provider` no longer defaults
  to `openai`; with neither it nor `--provider` / `provider` set, narration is refused with a
  message saying how to set it. Add `ai_provider = "claude"` (or `openai` / `gemini`).
- New previews: `cfg pr merge --dry-run` / `cfg_pr_merge(dry_run=true)` (state `would_merge`),
  `cfg --branch <b> commit --dry-run` (single and `--bulk-from`), `cfg branch delete --dry-run`.
- `cfg doctor --status`, `cfg init` and `cfg whoami` warn when MongoDB acknowledges writes from
  the primary alone (w:1), because a failover can roll back a write already reported as committed.
- Missing database drivers name the fix for pip and for uvx.

## 0.5.x → 0.6.0

No data or config migration. The change: impact analysis is part of `cfgit` now. `cfg impact`,
the `cfg rm` reference check, `code_refs` scanning and `--llm` narration work on a plain
`pip install cfgit`, with no extra dependencies.

### Upgrade

`cfgit-impact` 0.5.x pins `cfgit<0.6`, so `pip install -U cfgit` alone gives a dependency
conflict while it is installed. Remove it first (recommended):

```bash
pip uninstall -y cfgit-impact
pip install -U 'cfgit>=0.6'
```

With pipx: `pipx uninject cfgit cfgit-impact`, then `pipx upgrade cfgit`.

If you can't remove it yet, upgrade both together: `pip install -U cfgit cfgit-impact`.
`cfgit-impact` 0.6.0 is an empty compatibility package that re-exports `cfg.impact` under the
old names and emits a `DeprecationWarning`. It gets no versions after 0.6.x.

### What changes

- **Imports.** `cfg_impact.overview`, `cfg_impact.code_refs` and `cfg_impact.providers.*` are
  now `cfg.impact.overview`, `cfg.impact.code_refs` and `cfg.impact.providers.*`. The old names
  keep working only while the `cfgit-impact` 0.6 shim is installed.
- **`cfg rm` checks references on every install.** Without the plugin, 0.5 skipped the
  reference scan and deleted. 0.6 always scans and refuses with `blocked_by_references` when
  another record (or code, per `code_refs`) mentions the id; pass `--force` to delete anyway.
  `cfg promote --dry-run` always lists referencing records too.
- **Providers are synchronous.** `BaseImpactProvider.complete()` and `.narrate()` are plain
  methods now (they were `async`), and `cfg.impact.overview.overview()` no longer calls
  `asyncio.run`, so it also works inside a running event loop. `overview_with_optional_llm`
  is still an `async def` for old callers. A custom provider subclass must drop `async` from
  `complete`.
- **No `httpx`.** Narration uses the standard library. HTTPS uses `certifi`'s CA bundle when it
  is installed, otherwise the system store; on a python.org macOS build without either, run
  `Install Certificates.command` once (the error message says so).
- **Default Claude model** for narration is `claude-sonnet-5-5` (was `claude-sonnet-4-20250514`).
  Set `CFGIT_CLAUDE_MODEL` or pass `--model` to pin another.
- **Human output.** In a terminal, `cfg impact` prints a readable report instead of one JSON
  line; piped output and `--json` are unchanged (plus a `text` field). Each code reference now
  also has `path`, relative to the config file. The web UI's impact panel lists the code
  references.
- The `cfgit[impact]` extra still exists (and installs nothing), so pinned install lines keep
  resolving.

### MCP and agent-facing changes

These come from driving the MCP server with a fresh agent and fixing every place it was
misled. Scripts calling the MCP tools may need updating:

- **Unknown arguments are rejected.** FastMCP used to drop them silently, so `dry_run` passed
  to a tool without one (e.g. `cfg_pr_merge`) performed the real write. Tools now advertise
  `additionalProperties: false` and refuse extras.
- **`message` is required** on `cfg_commit`, `cfg_bulk_commit`, `cfg_set`, `cfg_add`,
  `cfg_rm` and `cfg_promote`.
- **`cfg_commit` requires `expected_live_oid`** (pass `null` to overwrite deliberately) and
  refuses a `doc_json` that would delete fields live has (`fields_removed`) unless
  `allow_remove_fields=true`; `cfg_bulk_commit` refuses such a batch the same way. The CLI
  is unchanged: a file is a full document by design. `doc_json` accepts an object.
- **`show` returns Extended JSON** (`cfg show`, `cfg_show`, the UI): `{"$date": ...}`,
  `{"$numberDecimal": ...}`, `{"$oid": ...}` instead of plain strings, so show → edit → commit
  round-trips without a type change. Scripts parsing `show` output see the wrappers.
  `cfg_show`'s default ref is spelled `=HEAD`.
- **Refusals carry a `state`** even when raised as errors: `type_change_blocked`,
  `validation_failed`, `secret_blocked`, `not_found`, `forbidden`, `commit_unknown`, ...
- **`cfg rm --dry-run`** on a referenced record returns state `blocked_by_references` (it said
  `would_delete` with a flag). The `impact` block lists records under `affected_records` and
  code hits under `code_references` (they were mixed in one list).
- **`cfg tag` refuses an existing tag name** unless `--force` / `force=true`.
- **`cfg promote` from `=live` refuses a drifted source** (`source_drifted`).
- **`+=` / `-=` with a list value** apply to each element (`orgs+=["a","b"]` adds a and b); it
  used to append the list as one nested element.
- **Commits fill in the id field and `live_when` values**, like `add`. A doc that left out its
  id used to be recorded without it and immediately read as drift. A doc whose id or
  `live_when` value contradicts the record is refused.

- **The MCP server is pinned to the `.cfg.toml` it started with.** A tool call passing another
  `config_file` is refused; set `CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1` in the server's env to allow it.
- **`cfg_pr_merge` refusals** (`stale`, `changed_outside_cfgit`) return status `dirty`; they said
  `ok` with `runtime_mutated: false`.
- **Restoring a clean record to the version it already has** returns `unchanged` and writes
  nothing (it used to add an identical version). A single-record `restore --dry-run` on a drifted
  record returns `changed_outside_cfgit`, like the real restore.
- **Remedy commands name their env** (`cfg --env prod ...`), and `next.actions` carries them as
  MCP tool calls.
- **Datetimes in JSON output always carry an offset** (`+00:00`); naive values from Mongo used to
  print without one. A naive and an aware datetime for the same instant are no longer a diff.

New: `cfg impact --from <proposed.json>` / `cfg_impact(doc_json=...)` (impact of a change before
making it), `adopt --dry-run`, `cfg set` over MCP accepts `"k=v"` strings, relative times
(`7d` / `12h` / `30m`) for `restore --as-of` too, `warnings` on writes that store a date as
text, `restore --discard-drift` / `discard_drift`, single-record `restore --dry-run`,
`import --dry-run` for a record or `--all`, `impact` in commit/set dry runs, server
instructions sent to MCP clients on connect, and a `commit_unknown` outcome: when the database
loses a commit acknowledgement, cfgit reads its own history row back and reports `committed`
or the original error, or `commit_unknown` (check `cfg log`) when it cannot tell.

## 0.4.x → 0.5.0

No data migration is needed. 0.5.0 reads the history, heads and config files 0.4.x wrote, and
no command or flag was removed or renamed. The changes below are behaviour changes, mostly
deliberate safety fixes, that can surprise a script or a workflow.

### Upgrade both packages together

`cfgit-impact` 0.4.7 pins `cfgit<0.5` and `cfgit-impact` 0.5.0 needs `cfgit>=0.5`:

```bash
pip install -U 'cfgit==0.5.0' 'cfgit-impact==0.5.0'
```

Upgrading only one gives a pip dependency-conflict warning and can break `cfg impact` / `cfg rm`.

### Writes that used to succeed and now refuse

**Type changes are refused (`TypeChangeBlocked`).** A write that would replace a live datetime,
decimal, ObjectId, binary or UUID with a different type, almost always an ISO string, is
refused instead of silently changing the stored type. Typical cause: a bulk payload built with
`json.dumps(doc, default=str)`. Fix the payload by sending those values as Extended JSON
(`{"$date": "2026-11-19T08:30:00Z"}`, `{"$numberDecimal": "1.5"}`, `{"$oid": "..."}`), which
`cfg export` and `cfg edit` already produce. Use `--allow-type-change` (`allow_type_change` in
MCP) only if the type change is intended; it is recorded in history. Setting such a field to
`null` is still allowed.

**Old export files can be refused over real datetimes.** Files written by `cfg export` 0.4.x
(`"version": 1`) hold dates as plain strings. Importing one with `import --from` over records
whose live values are datetimes hits the rule above. Either re-export with 0.5, convert those
fields to `{"$date": ...}`, or import with `--allow-type-change` if strings are what you want.
Preview first with `cfg import --from <file> --dry-run`: refused rows show as
`type_change_blocked`.

**Concurrent edits return `stale_base` (exit 2).** `cfg set`, `cfg edit` and `cfg promote`
compute the new document from the live one. If another write lands in between, 0.4.x
overwrote it. 0.5 refuses with state `stale_base` and writes nothing. Scripts that only treat
`committed` as success should rerun the same command on `stale_base`. A refused `cfg edit` saves
your edited document to a temp file (`your_edit_saved_to`). For full-document writes over MCP,
pass the oid you read as `expected_live_oid` to `cfg_commit` to get the same protection.

### Writes that no longer change things

**Ignored fields are never written.** In 0.4.x a full-document `commit`, `--bulk-from`,
`import --from`, restore or PR merge could change or delete fields matched by `ignore_patterns`
and nested `ignore_paths` (Mongo), or any ignored field including `ignore_fields` (Postgres),
with nothing in the diff or dry-run. 0.5 always keeps the live value of ignored content, drops
payload values for it, and never deletes it. If something relied on a commit setting an ignored
field (for example `updated_at` on Postgres), have the application write that field, or stop
ignoring it.

**Secret scan is narrower for non-text values.** Field-name rules (`block_fields`) no longer
block numbers, booleans, null or datetimes under a credential-like name (`max_tokens = 4096`
now commits). Strings and binary values are still checked, and value rules are unchanged.

### Output changes

**Export format `version: 2`.** `cfg export` now writes Extended JSON (`{"$date": ...}` etc.).
Do not import these files with cfgit 0.4.x: it writes the wrappers into the database as literal
objects.

**Timestamps carry a UTC offset on Mongo.** History timestamps in `cfg log`, `cfg status`,
`cfg.history()` and `cfg.heads()` now read `2026-11-28T17:30:46.623000+00:00`. On Mongo they
used to have no offset (`2026-11-28T17:30:46.623000`). Parse them as ISO-8601 with an offset.

**New fields in JSON output.** Existing fields are unchanged; new ones are added:
- `cfg log` entries: `changes` (field-level diff against the previous version).
- `cfg status` rows: `last_changed_at`; new states `deleted` (removed with `cfg rm`).
- `commit --bulk-from --dry-run` / `import --from --dry-run` summary: `type_change_blocked`,
  `validation_failed`.
- `cfg doctor`: `validation_failures`.

For anything built on history, prefer the documented contract in
[HISTORY_CONTRACT.md](HISTORY_CONTRACT.md) (`cfg.history`, `cfg.heads`) over cfgit's internal
history tables.

### Rarely relevant

**Downgrading after `cfg rm`.** 0.5 records deletes as tombstone versions. 0.4.x does not know
them: it shows those records as `missing`, and restoring the tombstone version brings back the
deleted content. Avoid downgrading once `cfg rm` has been used, or restore the records first.

**Custom storage adapters.** `cfg rm` sends `ApplyItem(delete_live=True)` through
`apply_many`. An adapter that ignores the flag records the tombstone but leaves the live
document. The bundled Mongo and Postgres adapters handle it.

### New, opt-in

Nothing below changes existing behaviour until you use or configure it: `cfg add`, `cfg rm`,
`cfg promote`, `cfg set field+=x` / `field-=x`, per-collection `validate`, `promote_ignore`,
`code_refs`, `[env.<name>.notify]`, `cfg log --since`. See [USAGE.md](USAGE.md) and
[CONFIGURATION.md](CONFIGURATION.md).
