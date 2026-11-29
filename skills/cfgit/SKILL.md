---
name: cfgit
description: Use cfgit to inspect, diff, version, adopt, restore, tag, and explain records in a live datastore without owning the datastore. Trigger when working in a repo that has `.cfg.toml`, the `cfg` CLI, or a cfgit MCP server, especially for runtime config, prompt, model routing, feature flag, or control-plane records.
---

# cfgit

Use cfgit as the safety layer around a live datastore. The app still reads and writes the datastore directly; cfgit records history beside it and detects drift from out-of-band writes.

## Rules

- Never write through a raw database client when a `cfg` operation can do the mutation.
- Never use cross-project Mongo URIs for writes. Remote managed Mongo writes are forbidden unless the user explicitly grants a per-turn exception and asks for that exact target.
- Treat `changed_outside_cfgit` as the central state. Do not commit over it. Run `cfg diff`, explain what changed, then ask: keep it (`cfg adopt`) or throw it away (`cfg restore <record> =HEAD --discard-drift`, which keeps the discarded doc in history meta).
- If `[branches] enabled = true`, draft risky changes on a non-main branch and open a cfgit PR. Branch commits and PR creation do not mutate runtime; `cfg pr merge` is the only branch command that does.
- At the start of a cfgit session, call `cfg_check_update` (or `cfg check-update --json`). If `data.update_available` is true and `data.snoozed` is false, tell the user the new version, show `data.notes` (what's new), and offer to upgrade (`pip install -U cfgit`) or snooze — call `cfg_check_update` with `snooze_days=30` if they want to be reminded later. NEVER upgrade for them. It is best-effort and silent when there is nothing to say; skip if `data.disabled` (they set `CFGIT_NO_UPDATE_CHECK`).
- Prefer `--json` for agent parsing. Output is otherwise human-on-a-TTY / JSON-when-piped; `CFG_OUTPUT=json|human|auto` overrides. To avoid repeating flags, `CFG_ENV`, `CFG_CONFIG`, and `CFG_AUTHOR` set session defaults, and cfgit discovers `.cfg.toml` by walking up from the cwd.
- Run `cfg doctor --status` to confirm where you are pointed (config, env, target db, identity mode + whether verified, reachability, tracked/drift counts) before mutating an unfamiliar env. It warns if a `needs_approval` env is still in `open` identity mode — writes there succeed UNAUDITED; surface that to the user.
- Use deterministic `cfg impact` first. Add `--llm` only when the user asks for LLM narration. Use `--against <collection:id>` when the user wants narration scoped to specific related records instead of the whole system.
- Before the FIRST `cfg import` against a new database or `.cfg.toml`, run `cfg doctor` (read-only). It reports every secret-deny match, oversized field, and key issue at once, with paste-ready `secret_fields`/`ignore_fields` snippets. Fix `.cfg.toml` from its output, then import. This avoids import failing one secret at a time.
- In `authenticated` or `enforced` identity mode, the process must already have a verified identity source, usually `CFGIT_IDENTITY_TOKEN` or a per-user DB principal. `--author` and MCP `author` are hints only; cfgit rejects them if they do not match the verified identity.
- Never paste raw human identity tokens into prompts, logs, commits, or history. For real setup secrets, prefer local CLI hashing: `printf '%s' '<private-token>' | cfg identity-hash --stdin`.
- If `cfg log`, `cfg show`, or the MCP envelope returns `bad_config` saying history exists under another env, stop and switch to the env name that wrote that history or fix `.cfg.toml`; do not treat an empty history rail as proof that the record was never committed.

## Setup from scratch

When the user has a datastore but no `.cfg.toml` yet, help them go from zero to a working (and, for shared/production stores, secured) setup. Do not invent secrets or run destructive commands; propose the config and the exact commands, and let the user supply URIs and tokens.

1. Write `.cfg.toml` at the repo/working root. Ask which datastore (`mongo`/`postgres`), which collections/tables to version, and the stable id field per collection. Put the connection string in an env var, never inline: `uri = "env:DEV_MONGODB_URI"`. Start with one `[env.<name>]`; add `prod` later. Minimal shape is in `docs/CONFIGURATION.md`.
2. Choose the identity mode for each env (`docs/IDENTITY_AND_ATTRIBUTION.md`):
   - `open` — no verified identity; fine for a local/dev store you own. `--author`/`CFG_AUTHOR` is taken at face value. A `needs_approval` env in `open` mode writes UNAUDITED — say so.
   - `authenticated` / `enforced` — for shared or production stores. Requires a verified identity source before any write.
3. For `authenticated`/`enforced` with token identity, set it up without leaking the secret:
   - The user picks a private token string. Hash it locally: `printf '%s' '<private-token>' | cfg identity-hash --stdin` (never put the raw token in a prompt, arg, or history).
   - Add the returned hash under the env: `tokens = [{ author = "alice@example.com", name = "alice-main", sha256 = "sha256:..." }]`, with `sources = ["token"]` and `token_env = "CFGIT_IDENTITY_TOKEN"`.
   - At runtime the process must export `CFGIT_IDENTITY_TOKEN='<the raw token>'`. Alternatively use `db_principal` identity (map DB users to authors) when each person already has their own DB credential — often cleaner than tokens.
4. Set permissions for shared stores: `[env.<name>.permissions] mode = "restricted"`, with `admins`/`writers` author globs and `admin_actions` for system-wide ops. In `open` permission mode anyone the identity layer accepts can write.
5. Initialize and verify, then first import:
   - `cfg init` (creates history/heads, and branch refs if `[branches] enabled = true`).
   - `cfg doctor --status --json` to confirm where you are pointed (config, env, target db, identity mode + whether verified, reachability). It warns if a `needs_approval` env is still in `open` identity mode.
   - `cfg doctor --json` (read-only) BEFORE the first import — apply its `secret_fields`/`ignore_fields` suggestions to `.cfg.toml` and re-run until `ok`.
   - `cfg import --all -m "initial import" --json`, then `cfg status --json`.
6. For a shared store, confirm identity is actually verified before real writes: `cfg whoami --json` → check `identity_mode` and `identity.authenticated`. A display fingerprint like `#abc12` is NOT proof.

## Workflow

0. Preflight a new config (first import only).
   - `cfg doctor --json` (writes nothing). If `ok` is false, apply the `suggestions` to `.cfg.toml` and re-run until clean.

1. Identify the env and record.
   - Record syntax is `collection:id`, for example `agent_configs:agent_planner`.
   - Use `cfg whoami --json` and `cfg status --json`.
   - In `whoami`, check `identity_mode`, `identity.authenticated`, and `identity_display`. A short fingerprint such as `#abc12` is display-only, not proof.

2. Inspect before mutation.
   - `cfg diff <record> =HEAD =live --json`
   - `cfg log <record> --json`
   - Use MCP `cfg_recent_history` when you need the latest cfgit commits across all configured records before choosing a record.
   - `cfg impact <record> =HEAD =live --json` (drift), or `cfg impact <record> --from <proposed.json> --json` for a change you have not made yet
   - Scoped LLM review, when explicitly needed: `cfg impact <record> =HEAD =live --against <related-record> --llm --json`
   - If history lookup reports an env mismatch, re-run against the stamped env before making changes.

3. Mutate through cfgit.
   - For a few scalar fields, prefer the fast path — no temp file needed:
     `cfg set <record> field=value other.nested=value -m "<message>" --json`.
     Values are JSON-coerced (`enabled=true`, `n=5`, `tags=["a","b"]`); prefix with `str:` to
     force a string (`version=str:1.0`). For one element of a list use `orgs+=abc` (append if
     absent) / `orgs-=abc` (remove every match) instead of rewriting the whole list.
     `cfg set` fetches the LIVE doc and routes through the
     same commit path, so it refuses on drift exactly like `commit` (it is not a raw write).
     Add `--dry-run` to preview the field-level delta without writing.
   - For a hand edit of the whole doc, `cfg edit <record> -m "<message>"` opens it in $EDITOR.
   - To move a change from dev to prod, use `cfg promote <record> --from dev --to prod --dry-run --json`, show the diff, then rerun with `-m` (never export/hand-edit/commit). Prod writes still need the user's explicit go.
   - To create a record, `cfg add <record> --from <file> -m "<message>" --json` (never a raw insert + import). To delete one, `cfg rm <record> -m "<message>" --json`; preview with `--dry-run` first. If it returns `blocked_by_references`, show the user `impact.affected_records` and ask before using `--force`. A deleted record shows as `deleted` in status and comes back with `cfg restore <record> @<seq>`.
   - For a large or scripted change, write the full target document to a temp JSON file.
   - Run `cfg commit <record> --from <file> -m "<message>" --json`.
   - Preview any commit before writing with `cfg commit <record> --from <file> --dry-run --json`
     (returns `would_commit` with the delta and `impact`, or `changed_outside_cfgit`/`noop`; writes nothing).
   - A commit replaces the WHOLE document. Start from the live doc (`cfg show <record> =live --json`, Extended JSON), edit it, and commit it; never send a partial doc to commit (use `cfg set`).
   - Every outcome carries a top-level `next` block (why + remedy + `commands`, and over MCP ready
     `actions`). Use it instead of guessing, but an action marked `writes: true` (adopt, restore,
     ...) is a suggestion: preview it and confirm with the user before running it, above all in
     production.
   - For a coupled multi-record change, write a batch JSON file and run `cfg commit --bulk-from <file> -m "<message>" --json`. The batch file can be `[{"record":"collection:id","doc":{...}}]` or `{"collection:id": {...}}`. Preview a collection-scale batch first with `cfg commit --bulk-from <file> --dry-run --json` — it reports each record's `would_commit`/`noop`/`changed_outside_cfgit` and writes nothing.
   - Before a risky bulk change, snapshot the current live docs with `cfg export --out backup.json --json` (a portable, re-importable artifact stamped with head seq/oid). If export prints a size warning, the config may be pointed at a data-plane collection (events/content/jobs) cfgit is not built to version — flag it. To roll back, `cfg import --from backup.json -m "<message>" --json` writes them back through the drift-guarded path (preview with `--dry-run`). If it returns `partial` with `cancelled: true` (the user interrupted), already-applied records are durable and rerunning the same command resumes. For an in-tool rollback with no file, use `cfg tag` + `cfg restore --tag` instead.
   - For a draft branch, use `cfg --branch <branch> commit <record> --from <file> -m "<message>" --json` or `cfg --branch <branch> commit --bulk-from <file> -m "<message>" --json`. This writes cfgit refs only; runtime is unchanged.
   - If commit returns `changed_outside_cfgit`, stop and inspect drift.
   - A `ValidationFailed` error lists what the collection's validator rejected; fix the document. Do not use `--no-validate` / `no_validate` unless the user explicitly asks for an emergency override (it is recorded in history).
   - When building a JSON payload from live docs, keep dates/decimals/ObjectIds as Extended JSON (`{"$date": "..."}`, `{"$numberDecimal": "..."}`, `{"$oid": "..."}`), never `default=str`. A `TypeChangeBlocked` refusal means the payload would turn a live datetime into a string; fix the payload rather than reaching for `--allow-type-change`.
   - If bulk commit returns `blocked`, no record was applied; inspect `failed`. If it returns `partial`, some records were applied before a race/failure; inspect `results`, `failed`, and `pending` before continuing.
   - If the result is `identity_required` or `forbidden`, do not retry with another author's string. Ask the user to provide the correct token/DB principal or change permissions.

4. Reconcile drift.
   - `cfg diff <record> =HEAD =live --json`
   - Keep it: `cfg adopt <record> -m "<message>" --json`
   - Throw it away: `cfg restore <record> =HEAD --discard-drift -m "<message>" --json` (preview with `--dry-run`; the discarded doc is kept in the history entry's `meta.discarded_drift`)
   - If `cfg doctor --status` reports a high drift ratio (many records `changed_outside_cfgit`), baseline the whole collection once with `cfg adopt --all -m "<message>" --json` so later edits and restore work without a per-record adopt.

5. Restore.
   - Single record: `cfg restore <record> <ref> --dry-run -m "<message>" --json` (shows the field changes), then without `--dry-run`
   - A system restore never deletes: records created after the tag/as-of point are reported (`not_in_tag` / `did_not_exist`) and stay live.
   - Tags are rollback points: `cfg tag <name>` refuses a name that already exists unless `--force`. `cfg tag` with no name lists them.
   - System preview: `cfg restore --as-of YYYY-MM-DD --dry-run -m "<message>" --json`
   - System apply only when the author is allowed: `cfg restore --as-of YYYY-MM-DD -m "<message>" --json`

6. Branch / PR flow when enabled.
   - `cfg branch list --json`
   - `cfg branch create <name> --from main --json`
   - `cfg --branch <name> commit <record> --from <file> -m "<message>" --json`
   - `cfg diff main..<name> --json`
   - `cfg pr create --base main --head <name> -m "<message>" --json`
   - `cfg pr merge <pr-id> --json` only after review. If merge returns `stale`, `changed_outside_cfgit`, or `atomicity_unavailable`, do not retry blindly; inspect current main/live drift or adapter capability first.

## MCP Tools

If the cfgit MCP server is available, prefer its tools over shelling out. The server sends
instructions on connect; the essentials:

- Records are `collection:id`. Refs: `=live`, `=HEAD`, `@<seq>`, `tag:<name>`, oid prefix.
  `env` defaults to `dev`: pass it explicitly for anything else, and get the user's go
  before writing to production.
- Write tools take a `message` (required on commit/bulk/set/add/rm/promote); always give a
  real reason. Unknown arguments are rejected (not ignored). The server is pinned to the
  `.cfg.toml` it started with: leave `config_file` unset.
- Partial edit: `cfg_set` (dotted paths; `field+=`/`field-=` for arrays, a list value
  applies per element). It recomputes from live atomically.
- Whole-document edit: `cfg_show(ref="=live")` → edit `data.doc` → `cfg_commit(doc_json,
  expected_live_oid=data.oid)`. `cfg_commit` replaces the record; a doc that drops fields
  is refused (`fields_removed`) unless `allow_remove_fields=true`. Keep Extended JSON
  values as they came from `cfg_show`.
- Preview everything first: `dry_run=true` on `cfg_set`, `cfg_commit`, `cfg_bulk_commit` (both
  also on a branch), `cfg_import`, `cfg_promote`, `cfg_rm`, `cfg_restore`, `cfg_adopt`,
  `cfg_pr_merge`, `cfg_branch_delete`. Previews include
  `impact` (referencing records and code). `cfg_impact(record, doc_json=<proposed doc>)`
  gives the full impact report for a change before you make it. Read `warnings` (e.g. a
  date sent as a plain string). `cfg_rm` previews return `blocked_by_references` when
  something still points at the record; show it and ask before `force=true`.
- Drift: `cfg_adopt` keeps it, `cfg_restore(record, ref="=HEAD", discard_drift=true)`
  discards it.
- `cfg_promote` with the default `ref="=live"` refuses a drifted source
  (`source_drifted`); adopt it in the source env or promote `@<seq>`.
- Branch on the envelope's `status` and `state`, not on MCP errors. On a refusal, `next.actions`
  are ready tool calls (with the right `env`); `next.commands` are the CLI spelling. Actions marked
  `writes: true` need a dry run and the user's go first. A result with `warnings` about a
  `needs_approval` env means: stop and confirm with the user before writing there again.
- A PR merge refused for drift: discarding the drift keeps the PR mergeable; adopting it makes the
  PR stale (then re-commit the change on the branch from current main and open a new PR). `stale_base`: re-read and redo the edit (`cfg_set`: just
  rerun). `commit_unknown`: check `cfg_log` for the `seq` in `data.records` before retrying.

Tools:

- Look: `cfg_whoami`, `cfg_status`, `cfg_doctor`, `cfg_diff`, `cfg_impact` (stored refs;
  includes `code_references` file:line hits when the collection sets `code_refs`),
  `cfg_show`, `cfg_log` (entries include `changes`; `since` bounds it),
  `cfg_recent_history`, `cfg_export`, `cfg_fsck`
- Write: `cfg_set`, `cfg_commit`, `cfg_bulk_commit`, `cfg_add` (insert + version 1),
  `cfg_rm` (tombstone; refuses while referenced unless `force`), `cfg_adopt`,
  `cfg_restore`, `cfg_promote` (through the target env's rules; prod needs the user's go),
  `cfg_import` (`from_export` restores a snapshot), `cfg_tag`, `cfg_init`
- Branches/PRs: `cfg_branch_list`, `cfg_branch_create`, `cfg_branch_delete`,
  `cfg_branch_diff` (`range="main..<branch>"`), `cfg_branch_log`, `cfg_pr_create`,
  `cfg_pr_list`, `cfg_pr_show`, `cfg_pr_close`, `cfg_pr_merge` (the only one that changes
  runtime; batch-atomic, `atomicity_unavailable` means nothing changed)
- Setup: `cfg_identity_hash` (prefer the local CLI for real tokens: MCP clients may log
  tool inputs), `cfg_check_update` (never upgrades; `snooze_days` to snooze)

For MCP bulk commits, pass `items` as structured JSON (`[{record, doc}]`) when the client
supports it; use a JSON string only when the client cannot send nested objects cleanly.
For history/env mismatches (`status="error"`, `code=6`), surface the `message` to the user
and do not continue mutating.
