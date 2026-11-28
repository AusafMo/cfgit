# Upgrading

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
