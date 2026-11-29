# Usage

This guide covers the day-to-day cfgit workflow. Upgrading from 0.4.x? Read
[UPGRADING.md](UPGRADING.md) first.

## Try it without a database

```bash
uvx --python 3.12 --from 'cfgit[demo]' cfg demo
```

`cfg demo` starts a throwaway Postgres (embedded, so no Docker needed; it falls back to a
`postgres:16-alpine` container where the embedded one has no build, such as Linux ARM), seeds three
sample config records and plays the core story with real commands: a tracked change, an edit made
straight in the database, the refusal, `diff`, `adopt`, `restore --discard-drift` and `restore @1`.
It runs in a temp directory, never reads your `.cfg.toml` or `CFG_*` settings, and removes
everything when it ends.

- `--step` waits for Enter between steps; `--fast` drops the pauses.
- `--keep` leaves the database running and prints the config path and the MCP server config, so you
  can try commands yourself or hand it to an agent and watch the same refusal there.
  `cfg demo --stop` shuts it down.

The `--python 3.12` pin is there because the embedded Postgres package ships builds up to Python
3.12; uv downloads that Python for you.

## Initial setup

Create `.cfg.toml`, then initialize cfgit's history tables or collections:

```bash
cfg init
```

Import the current live records as the initial history:

```bash
cfg import --all -m "initial import"
```

Check that everything is clean:

```bash
cfg status
```

## Check current state

```bash
cfg whoami
cfg status
cfg status agent_configs:agent_planner
```

States:

- `clean`: live record matches cfgit's HEAD.
- `new`: live record exists but cfgit has no history for it.
- `changed_outside_cfgit`: live record differs from cfgit's HEAD.
- `missing`: cfgit has history but the live record is missing.
- `not_found`: neither live nor history exists for that record.

Exit code `2` means drift was found.

## Identity

In the default `open` mode, cfgit records your git email or explicit `--author`
as attribution. In `authenticated` or `enforced` mode, cfgit verifies identity
before mutating history.

For token identity, each human keeps a private memorable string locally:

```bash
export CFGIT_IDENTITY_TOKEN='imkanyewest'
cfg whoami
```

The raw string is never written to history. Configure only its full SHA-256 hash:

```bash
printf '%s' 'imkanyewest' | cfg identity-hash --stdin
```

History and `whoami` show the author plus a short fingerprint, such as
`alice@example.com#abc12`. That fingerprint is display-only and cannot be used
as a login token.

## Diff

Compare saved HEAD to live:

```bash
cfg diff agent_configs:agent_planner
```

Compare explicit refs:

```bash
cfg diff agent_configs:agent_planner @1 @3
cfg diff agent_configs:agent_planner tag:june7-good =live
```

Use JSON for scripts:

```bash
cfg --json diff agent_configs:agent_planner =HEAD =live
```

## Commit

cfgit commits full JSON documents: a commit replaces the whole record, so fields left out
of the document are deleted (over MCP that is refused unless `allow_remove_fields=true`).
The id field and `live_when` values are filled in for you. For a partial edit use
`cfg set`. Write the intended document to a file, then:

```bash
cfg commit agent_configs:agent_planner --from planner.json -m "adjust planner model"
```

For a multi-record change, write a batch file:

```json
[
  {"record": "agent_configs:planner", "doc": {"config_id": "planner", "model": "fast"}},
  {"record": "modelgarden_models:openai/gpt-4o-mini", "doc": {"model_path": "openai/gpt-4o-mini"}}
]
```

Then commit it:

```bash
cfg commit --bulk-from batch.json -m "switch planner routing"
```

Bulk commit preflights every target before writing. If any record has un-adopted
drift, is missing, duplicates another target, or trips the secret policy, no
record in the batch is applied. Add `--dry-run` to preview the per-record delta for the whole
batch (`would_commit` / `noop` / `changed_outside_cfgit`) without writing — run it before any
collection-scale replace:

```bash
cfg commit --bulk-from batch.json --dry-run
```

## Snapshot and restore a collection

`cfg export` writes a portable, re-importable snapshot of the current live documents, each
stamped with its cfgit head seq/oid. `cfg import --from` writes those documents back through the
drift-guarded bulk-commit path, so the restore is recorded in history like any other change.
Together they make "back it up, do the bulk change, roll it back" a fully in-cfgit workflow:

```bash
cfg export --out backup.json                    # snapshot every collection to a file
cfg export modelgarden_models:openai/gpt-4o-mini  # or one record, to stdout
# ... risky bulk change ...
cfg import --from backup.json --dry-run          # preview the restore
cfg import --from backup.json -m "restore from backup"
```

For an in-tool rollback without a file, use `cfg tag` + `cfg restore --tag` (or
`cfg restore --as-of <date>`) instead — see [Tags](#tags) and [Restore](#restore). Both record
the restore in history; export/import additionally gives you a standalone file to keep or share.

`cfg export` warns (without stopping) when a snapshot is large by control-plane standards — a
strong hint that the config points at a data-plane collection (events, user content, jobs),
which cfgit is not designed to version. If you cancel an `import --from` partway, cfgit reports
`partial` with `cancelled: true` listing what committed and what is still pending; each record
is applied atomically, so rerunning the same command resumes (already-applied records are
no-ops).

If the live record changed after cfgit last recorded it, commit returns
`changed_outside_cfgit` and does not apply your document. Inspect the drift first:

```bash
cfg diff agent_configs:agent_planner =HEAD =live
```

Then adopt or resolve manually.

`commit`, `import`, and `adopt` also scan the would-be-stored document for
secret-shaped fields and values from `[secrets]`. Field-name rules apply to string
values only (a numeric `pixels_per_token` is not a secret); value rules always apply.
Fields in `secret_fields` are stripped before history. Use `--allow-secret` only for
intentional fixtures or false positives; cfgit records that override in history metadata.

### Dates and other typed values

JSON has no datetime, decimal or ObjectId, so cfgit uses MongoDB Extended JSON wherever a
document leaves as a file and comes back:

- `cfg export` (artifact `version: 2`) and the `cfg edit` temp file write
  `{"$date": "2026-11-19T08:30:00.123000Z"}`, `{"$numberDecimal": "1.50"}`, `{"$oid": "..."}`.
- Every write path (`commit`, `--bulk-from`, `import --from`, `set`, `edit`, MCP) decodes those
  wrappers at any depth (`$date` also accepts epoch millis and `{"$numberLong": ...}`). Plain ISO
  strings are never guessed into dates.
- Binary and UUID values travel as `{"$binary": {"base64": ..., "subType": ...}}` / `{"$uuid": ...}`.
  On Postgres (jsonb cannot hold them) these two wrappers are stored as-is.
- Because wrappers are decoded, a document that *stores* a literal `{"$date": ...}` object as
  data (e.g. jsonb migrated with mongoexport) has it turned into a date on full-document writes
  (`commit --from`, `edit`, `import --from`). `cfg set` leaves the rest of the doc untouched.
- A write that would replace a live datetime/decimal/ObjectId/binary/UUID with another type (for
  example an ISO string produced by `json.dumps(..., default=str)`) is refused with
  `TypeChangeBlocked`, listing every path. Hashes render both forms identically, so without the
  guard the change would be invisible in `diff` and `--dry-run`. `--allow-type-change` overrides
  it and is recorded in history metadata (`allow_type_change`, `type_changes`). Setting such a
  field to `null` is allowed (that change is visible in the hash and the diff).
- `diff` and `--dry-run` mark type-only changes, e.g. `change meta.at (datetime -> str)`.
- `commit --bulk-from --dry-run` reports every blocked row as `type_change_blocked` instead of
  stopping at the first.

Export files written by this version (`version: 2`) need cfgit 0.5 or later to import; older
versions would write the `{"$date": ...}` wrappers literally. Export files from 0.4.7 and earlier
(`version: 1`) hold dates as plain strings; importing one
over records that hold real datetimes is refused by the guard. Convert those fields to
`{"$date": ...}` first, or re-export with the current version.

## Preview a commit

Add `--dry-run` to a single-record commit to see the exact field-level delta versus the live
record and exit without writing. It returns `would_commit` with the changes, or the same
`changed_outside_cfgit` / `noop` a real commit would, and still runs the secret policy so a
blocked secret surfaces before you write:

```bash
cfg commit agent_configs:agent_planner --from planner.json --dry-run
```

## Fast field edits (set / edit)

For a few scalar fields you do not need a full document or a temp file. `cfg set` fetches the
live document, applies your changes, and commits through the same path as `cfg commit` — so it
still refuses on out-of-band drift instead of clobbering it (it is not a raw write):

```bash
cfg set modelgarden_models:openai/gpt-4o-mini enabled=true retry.max=3 -m "enable + retry"
```

Paths are dotted, with list indices as `tags[0]`. Values are JSON-coerced — `enabled=true`
becomes a boolean, `n=5` an integer, `tags=["a","b"]` a list — and a `str:` prefix forces a
string (`version=str:1.0`). Add `--dry-run` to preview. To hand-edit the whole document in your
`$EDITOR` instead, use `cfg edit <record> -m "message"`.

### List edits

To add or remove one element of an array (an allowlist, tags) without retyping the list:

```bash
cfg set feature_flags:new_router orgs+=abc123 -m "enable for abc123"   # append if absent
cfg set feature_flags:new_router orgs-=abc123 -m "disable for abc123"  # remove every occurrence
cfg set feature_flags:new_router tags+=a tags+=b -m "two tags"         # several in one commit
```

- The field must be an array; `+=` creates it if the field is missing, `-=` on a missing field
  does nothing.
- Values are coerced like `=`: `ids-=5` removes the number 5, `ids-=str:5` the string "5".
- `--dry-run` shows the resulting list.
- The list is computed from the live document at write time. If the record changes between the
  read and the write (another `cfg set` on the same list, say), the commit refuses with
  `stale_base` instead of dropping the other change; rerun the same command. `cfg edit` and
  `cfg promote` get the same protection.
- Matching is type-strict: `flags-=1` does not remove `true`, and Extended JSON values work
  (`owners-={"$oid": "..."}`).
- MCP / actions: `{"orgs+=": "abc123"}` or `[{"field": "orgs", "op": "append", "value": "abc123"}]`
  (`op` is `set`, `append` or `remove`).
- For a full-document read-modify-write over MCP, pass the oid you read (`cfg_show` with ref
  `=live`) as `expected_live_oid` to `cfg_commit`; it refuses with `stale_base` if live moved.
- If `cfg edit` is refused because the record changed while your editor was open, your edited
  document is saved to a temp file (`your_edit_saved_to`) so you can re-apply it.

## Create and delete records

```bash
cfg add feature_flags:new_router --from flag.json -m "new flag"     # insert + version 1
cfg add feature_flags:new_router --from flag.json --dry-run         # validate, write nothing
cfg rm feature_flags:old_router -m "flag fully rolled out" --dry-run # who references it?
cfg rm feature_flags:old_router -m "flag fully rolled out"
cfg restore feature_flags:old_router @3 -m "undo rm"                # bring it back
```

`cfg add` inserts the live doc and records its first version (`op: add`) in one transaction, so
a failed write never leaves an untracked live row. It refuses if a live doc with that id exists.
The id field and any `live_when` values are filled in for you; on Mongo, a new `_id` is assigned
up front when `_id` is not ignored, so the record is `clean` right after the add. The secret scan
runs as on `commit`.

`cfg rm` deletes the live doc and records a tombstone version (`op: delete`) that carries the
last doc, in one transaction. It refuses on drift like `commit`, and it first scans other records for mentions of the id and refuses with
`blocked_by_references` (listing them) unless you pass `--force`. A removed record shows as
`deleted` in `status` and the UI; `cfg restore <record> @<seq>` re-inserts that version, and
`cfg add` can create it again with history continuing from the tombstone.

Restoring a single record *to* a tombstone (`cfg restore <record> @<delete seq>`) is refused:
a tombstone has no content to restore; use `cfg rm` to delete. `diff` treats a tombstone as an
empty document. System-wide `restore --tag/--as-of` never resurrects or deletes on a tombstone: a record that
was deleted at the target point is reported (`unchanged` or `deleted_at_target`) and left alone.

Both are permission-checked as the actions `add` and `rm`, so a stricter env can make deletes
admin-only with `admin_actions = ["rm"]`. The reference check matches the id as a whole token
(`router` does not match `new_router`). Bulk forms are not supported yet.

## Promote between environments

Move a record from one env to another without hand-copying JSON:

```bash
cfg promote feature_flags:new_router --from dev --to prod --dry-run        # diff vs prod + impact
cfg promote feature_flags:new_router --from dev --to prod -m "ship 50%"
cfg promote feature_flags:new_router --from dev --to prod --ref @7 -m "ship v7"   # a specific version
cfg promote --tag release-x --from dev --to prod -m "release x"             # every tagged record
```

- The source version is the live doc by default, or `--ref @<seq>` / `=HEAD` / `tag:<name>` / an oid.
  A tracked source whose live doc was changed outside cfgit is refused (`source_drifted`), so an
  unreviewed edit never ships: adopt it in the source env first, or promote a recorded `@<seq>`.
- It is written through the **target's** normal `commit` path (or `add` when the record does
  not exist there yet): the target env's identity, permissions, validator, type guard and drift
  guard all apply, and the history entry is authored by you in the target env.
- The target's history records provenance: `meta.promoted_from = {env, ref, seq, oid}`.
- Env-local values stay put: the collection's `ignore_*` fields, `secret_fields` and
  `promote_ignore` paths keep the target's values (and are left out when creating).
- `--tag` preflights every tagged record (drift, validation, type guard) and writes nothing if
  any would be refused. Records deleted in the source are reported as `deleted_in_source`, never
  deleted in the target.
- `--dry-run` shows the field-level diff against the target, plus the records in the target that
  reference the id.
- A storage `_id` is never copied: the target keeps its own (a new record gets a fresh one).
- Permission action `promote` is checked in the target env on top of `commit`/`add`, so
  `admin_actions = ["promote"]` restricts promotion specifically.
- If the target record is written by someone else while the promote runs, it refuses with
  `stale_base` instead of reverting that write; `--tag` stops at that record and reports
  `partial` with what landed.

## Situational awareness

`cfg doctor --status` prints a one-look header of where you are pointed: resolved config file,
env, target database, identity mode and whether it is verified, store reachability, and the
number of tracked and drifted records. If a `needs_approval` environment is still in `open`
identity mode — so writes would succeed unaudited — it prints a warning with the fix. That same
warning also prints on any mutating command against such an environment; suppress it in scripts
with `CFG_WARN_OPEN_MODE=0`.

## Guidance on every outcome

Every refusal and terminal outcome carries a `next` block: a plain-language reason plus the
exact next command(s) to run (for drift, that is `cfg diff` then `cfg adopt`). On the CLI it
prints to stderr; over `--json` and MCP it is a structured `next` field, so agents can follow
`next.commands` without guessing.

## Branches and PRs

Branching is opt-in:

```toml
[branches]
enabled = true
refs_collection = "cfgit_refs"
default_branch = "main"
```

Run `cfg init` after enabling it. The default `main` branch is the live runtime
line. Branch and PR objects live in cfgit's refs store; they do not replace
runtime records.

Create a branch and draft a single-record change:

```bash
cfg branch create router-test --from main
cfg --branch router-test commit agent_configs:agent_planner --from planner.json -m "try router"
cfg diff main..router-test
cfg --branch router-test log
```

Draft a multi-record change with the same bulk file format:

```bash
cfg --branch router-test commit --bulk-from batch.json -m "try router batch"
```

Open and merge a PR:

```bash
cfg pr create --base main --head router-test -m "review router"
cfg pr list
cfg pr show <pr-id>
cfg pr merge <pr-id> --dry-run   # every merge check + each record's change; writes nothing
cfg pr merge <pr-id>
```

Previews exist for the other branch writes too: `cfg --branch <b> commit ... --dry-run` shows
the change against the branch's current draft (or main), and `cfg branch delete <b> --dry-run`
lists the draft commits and records that would go.

`cfg pr merge` is the only branch/PR command that mutates runtime. It writes a
normal canonical history entry with `op = "merge"` and source PR metadata. It
refuses stale main heads and live drift. Multi-record PR merge requires adapter
batch atomicity: all runtime records, canonical history/head updates, and the PR
status update commit together or roll back together.

`cfg switch <branch>` only writes local CLI state under `.cfgit/state.json`.
It does not change runtime. Agents and scripts should prefer explicit
`--branch <name>` so the target is visible in logs.

## Adopt drift

When a record was changed by a script, admin console, database shell, or another
tool, adopt it into history:

```bash
cfg adopt agent_configs:agent_planner -m "adopt admin console edit"
```

Adopt every currently drifted record:

```bash
cfg adopt --all -m "adopt live drift after release testing"
```

Adopt does not change the live record. It records the current live record as the
new HEAD.

To throw the out-of-band change away instead, restore the recorded version over it:

```bash
cfg restore agent_configs:agent_planner =HEAD --discard-drift --dry-run -m "preview"
cfg restore agent_configs:agent_planner =HEAD --discard-drift -m "discard console edit"
```

Without `--discard-drift` a restore refuses on a drifted record. With it, the live doc
that gets overwritten is kept in the new history entry's `meta.discarded_drift` (secret
fields stripped), so the discarded change stays on record. A write that lands after
cfgit read the drifted doc still refuses.

## Log and show

```bash
cfg log agent_configs:agent_planner
cfg log agent_configs:agent_planner --since 30d -n 50   # each entry lists the fields that changed
cfg show agent_configs:agent_planner =HEAD
cfg show agent_configs:agent_planner =live      # what the database holds now
cfg show agent_configs:agent_planner @2
cfg show agent_configs:agent_planner tag:june7-good
```

`show` prints the document as Extended JSON (`{"$date": ...}`, `{"$numberDecimal": ...},
`{"$oid": ...}`), the same form `export` writes and `commit`/`set`/`add` accept, so a
shown document can be edited and committed back without changing a stored type. Its `oid`
for `=live` is what `cfg_commit`'s `expected_live_oid` wants.

Each `log` entry carries `changes`, the field-level diff against the previous version. Tools
that report on history should use the documented contract in
[HISTORY_CONTRACT.md](HISTORY_CONTRACT.md) (`cfg.history` / `cfg.heads` in Python) instead of
reading cfgit's history tables directly.

## Tags

Tag the current HEAD of every configured record:

```bash
cfg tag before-router-change
cfg tag                         # list the existing tags
```

A tag name that already exists is refused: reusing it would silently move the rollback
point. Pass `--force` to add the current versions to an existing tag (restore then uses
each record's newest tagged version).

Restore by tag later:

```bash
cfg restore --tag before-router-change --dry-run -m "preview restore"
cfg restore --tag before-router-change -m "restore known-good router state"
```

## Restore

Single-record restore (preview first; it lists the field changes):

```bash
cfg restore agent_configs:agent_planner @2 --dry-run -m "preview"
cfg restore agent_configs:agent_planner @2 -m "restore planner behavior"
```

System restore by timestamp:

```bash
cfg restore --as-of 2026-06-07 --dry-run -m "preview June 7 state"
cfg restore --as-of 2026-06-07 -m "restore June 7 state"
```

System restore is non-destructive. It writes new history entries on top rather
than deleting history, and it never deletes records: one created after the tag or
timestamp is reported (`not_in_tag` / `did_not_exist`) and stays live. Remove it with
`cfg rm` if it should go.

## Impact

Deterministic local impact summary:

```bash
cfg impact agent_configs:agent_planner
```

Optional LLM narration:

```bash
cfg impact agent_configs:agent_planner --llm --json
```

Scope LLM narration to selected related records instead of the whole system:

```bash
cfg impact agent_configs:agent_planner \
  --against agent_configs:critic \
  --against modelgarden_models:openai/gpt-4o-mini \
  --llm --json
```

If the collection sets `code_refs` (see CONFIGURATION.md), the report also includes
`code_references`: each `file:line` in your application code that reads this record's id, or
an explicit "no code reference found", which is how a stale-record check finds rows nothing
reads any more.

The LLM provider layer lives in `cfg.impact.providers` and uses only the standard library.
`--llm` is blocked unless the record is allowlisted in `[connections].share_with_ai`.
Providers are selected with `[connections].ai_provider` or `--provider`: `claude`, `openai`,
or `gemini`. In a terminal, `cfg impact` prints a readable report (risk, references, code
`file:line` hits, narration); pipe it or pass `--json` for the full JSON.

## UI

```bash
cfg ui
```

The UI binds to `127.0.0.1`. It is a local operator surface over the same action
layer as the CLI and MCP server. Before a record is selected, the middle rail
shows recent activity across all configured records: current live drift plus the
latest cfgit history entries. Selecting one of those entries opens that record's
normal history and diff view.

## Output mode

By default output is human-readable when stdout is a terminal and JSON when piped or
redirected, so interactive use reads well while pipelines stay parseable. Control it with
`CFG_OUTPUT`:

```bash
cfg status                       # human on a TTY, JSON when piped
cfg --json status                # always JSON
CFG_OUTPUT=json cfg status       # always JSON
CFG_OUTPUT=human cfg status      # always human
```

`--json` and `CFG_OUTPUT=json` always force JSON. Agents and scripts should branch on `status`
and `state`, not on human-readable text.

## Session defaults

To avoid repeating flags, set environment defaults once:

```bash
export CFG_ENV=prod        # default for --env
export CFG_CONFIG=./cfgit/aistudio.cfg.toml   # default for --config-file
export CFG_AUTHOR=you@example.com             # default author (open identity mode)
```

cfgit also discovers `.cfg.toml` by walking up from the current directory, so you can run it
from a subdirectory without `--config-file`. Global flags (`--config-file`, `--env`, `--author`,
`--branch`, `--json`) go before the subcommand: `cfg --env prod status`.

## Updates

cfgit checks PyPI for a newer release on cheap read commands (`status`/`doctor`/`whoami`/`log`),
throttled to once a day. For an interactive terminal it prints a one-line nudge to stderr with a
short "what's new" excerpt from the release notes — never on `--json`/piped output, and it never
upgrades for you:

```bash
cfg check-update              # force a check now (shows what's new + the release link)
cfg check-update --snooze 30  # don't remind me for 30 days
```

Set `CFGIT_NO_UPDATE_CHECK=1` to disable the check entirely. Over MCP, the `cfg_check_update` tool
does the same (pass `snooze_days` to snooze); agents should offer the upgrade but never run it.
The check is best-effort — if the network is unavailable it stays silent.
