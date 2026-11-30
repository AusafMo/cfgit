# Configuration

cfgit reads `.cfg.toml` from the current directory by default. You can also pass:

```bash
cfg --config-file /path/to/.cfg.toml status
```

## Minimal shape

```toml
[project]
name = "runtime-control-plane"

[history]
history_collection = "config_history"
heads_collection = "config_heads"

[[collection]]
name = "agent_configs"
id_field = "config_id"
live_when = { is_active = true }
ignore_fields = ["_id", "is_active", "updated_at", "updated_by"]
secret_fields = []

[env.dev]
database = "mongo"
uri = "env:DEV_MONGODB_URI"
db = "my-dev-db"
needs_approval = false

[env.dev.identity]
mode = "open"

[env.dev.permissions]
mode = "open"
admins = []
writers = []
admin_actions = ["restore_system"]
```

## Project

```toml
[project]
name = "runtime-control-plane"
```

Used for display and operator context.

## History

```toml
[history]
history_collection = "config_history"
heads_collection = "config_heads"
```

For Mongo, these are collection names. For Postgres, these are table names.

## Collections

Each `[[collection]]` declares a live collection or table cfgit versions in place.

```toml
[[collection]]
name = "modelgarden_models"
id_field = "model_path"
live_when = { }
ignore_fields = ["_id", "updated_at", "updated_by"]
ignore_patterns = ["backup_*"]
ignore_paths = []
secret_fields = ["provider_config.api_key"]
```

Fields:

- `name`: live collection or table name.
- `id_field`: stable id field for the record.
- `live_when`: selector for the live record when multiple rows or docs share an id.
- `ignore_fields`: top-level fields cfgit does not version.
- `ignore_patterns`: top-level glob patterns cfgit does not version.
- `ignore_paths`: dotted nested paths cfgit does not version (e.g. `meta.migrated_at`). Inside a
  list of sub-documents, name the list with `[]`: `endpoints[].stats` is `stats` in every element
  of `endpoints`. A trailing `[]` (`aliases[]`) names the list itself.

Ignored content is left out of hashes, diffs, dry-runs and history comparisons, and cfgit
never changes it: on every write (commit, bulk, import, restore, promote, merge) the live value
is kept, a value sent in the payload is dropped, and an ignored field missing from the payload
is not deleted. Use these for fields your application owns (timestamps, backups, migration
markers).
- `secret_fields`: dotted paths stripped from stored history, `[]` included as above (the secret
  refusal and `cfg doctor` print paths in this form). On every write the live value comes back
  wherever the payload has none, in each list element too; a list element is never invented.
- `validate`: optional write-time validator, see below.
- `promote_ignore`: dotted paths `cfg promote` never copies between envs (endpoints, keys,
  env-local ids); the target keeps its own values.
- `code_refs`: where application code reads records of this collection by id, for
  `cfg impact` and `cfg rm`:

  ```toml
  code_refs = { roots = ["app"], pattern = '''feature_flags\.(?:is_on|mode)\(\s*["']{id}["']''', globs = ["*.py"] }
  ```

  `roots` are relative to the config file; `pattern` is a regex where `{id}` is replaced by the
  escaped record id (default: the id in quotes); `globs` optionally limits file names.
  `cfg impact` lists `code_references` (`file:line`) and says when no code reads the record;
  `cfg rm` refuses while code still references the id, unless `--force`.

### Validation

A collection can reject bad documents before they are written:

```toml
[[collection]]
name = "feature_flags"
id_field = "name"
validate = { schema = "schemas/feature_flags.json" }   # JSON Schema, path relative to this file
# or
validate = { python = "flag_rules:validate" }           # fn(doc) -> list[str] of problems
```

- It runs on every write path before anything is written: `commit`, `--bulk-from`, `set`,
  `edit`, `add`, `import --from`, `restore` (single record and system-wide), branch commits and
  `pr merge`. Any problem refuses the write with `ValidationFailed` and the list of problems;
  `commit --bulk-from --dry-run` reports each failing row as `validation_failed`.
- JSON Schema needs `pip install 'cfgit[validate]'` (jsonschema). It sees the doc's JSON view:
  datetimes as ISO strings (so `"format": "date-time"` works), decimals and ObjectIds as strings.
  `format` keywords are checked.
- A Python validator gets the doc exactly as it will be written and returns a list of problem
  strings (empty or `None` means valid). The config file's folder is on the import path, so a
  module can sit next to `.cfg.toml`. A validator that raises counts as a failure.
- Restores validate the version with live `secret_fields` values put back, because that is what
  the adapter writes.
- Commits validate the doc with live `secret_fields` values put back too (what is actually stored).
- A validator that cannot load (missing schema file, jsonschema not installed, import error)
  refuses writes with that reason; `--no-validate` still works, and `cfg doctor` reports it.
- `--no-validate` (CLI) / `no_validate` (MCP) writes anyway for an emergency and records
  `validation_skipped`, the author, the reason and the problems in history metadata.
- `cfg doctor` lists live documents that fail their validator under `validation_failures`.

## Environments

```toml
[env.dev]
database = "mongo"
uri = "env:DEV_MONGODB_URI"
db = "my-dev-db"
needs_approval = false
```

Fields:

- `database`: `mongo` or `postgres`.
- `uri`: literal URI or `env:VAR_NAME`.
- `db`: database name. Required by Mongo. Informational for Postgres.
- `needs_approval`: reserved for the future approval provider.

When `uri` is `env:DEV_MONGODB_URI`, cfgit reads that environment variable.

### Notifications

```toml
[env.prod.notify]
webhook = "env:CFGIT_PROD_WEBHOOK"          # generic JSON POST
slack_webhook = "env:CFGIT_PROD_SLACK"      # Slack incoming webhook (Block Kit message)
collections = ["feature_flags", "prompts"]   # optional filter; default every collection
include_values = false                       # default: field paths only, never values
```

After every successful runtime write in that env (`commit`, `set`, `edit`, `--bulk-from`,
`import --from`, `add`, `rm`, `restore`, `promote`, `pr merge`) cfgit posts one event per
operation:

```json
{"env": "prod", "op": "commit", "author": "ops@example.com", "message": "ship 50%",
 "at": "2026-11-28T10:12:03+00:00", "count": 1,
 "records": [{"record": "feature_flags:new_router", "collection": "feature_flags",
              "record_id": "new_router", "seq": 3, "oid": "0d84...", "changed_paths": ["percent"]}]}
```

`op` is `commit`, `add`, `delete`, `restore`, `merge` or `promote`; a promote also carries
`from_env`.

The Slack message is a Block Kit card: a header saying what happened (`planner promoted to
prod`, `3 records updated in prod`), the author and commit message, then fields for the record
and seq, the changed field paths and, for a promote, `dev → prod`, and a footer with the time
in each reader's timezone. A bulk operation lists up to 10 records. Field values are never
included in the Slack message, even with `include_values`. With `include_values = true` each record
also carries `changes` (before/after; `secret_fields` and ignored fields are never included).
A bulk operation sends one event listing every record it changed. Delivery is best effort: a
failure or timeout (5s) is reported on stderr and never fails or rolls back the write. URLs may
be literal or `env:VAR`; an unset variable skips that target with a warning.

## Permissions

cfgit is open by default:

```toml
[env.dev.permissions]
mode = "open"
```

Restricted mode checks every mutating operation at the engine boundary:

```toml
[env.prod.permissions]
mode = "restricted"
admins = ["alice@example.com"]
writers = ["*@example.com"]
admin_actions = ["init", "restore_system"]
```

Roles:

- `writers`: can commit, adopt, tag, and restore individual records.
- `admins`: can do writer actions plus configured `admin_actions`.
- `admin_actions`: actions that require admin role, such as `restore_system` or `rm`.

Patterns use shell-style matching.

## Identity

Identity controls how much cfgit trusts the `author` it records. It is
configured per environment.

```toml
[env.dev.identity]
mode = "open"
fingerprint_chars = 5

[env.prod.identity]
mode = "authenticated"
sources = ["token", "db_principal"]
token_env = "CFGIT_IDENTITY_TOKEN"
fingerprint_chars = 5
principal_map = { "alice_db" = "alice@example.com" }
tokens = [
  { author = "alice@example.com", name = "alice-main", sha256 = "sha256:0000000000000000000000000000000000000000000000000000000000000000" },
]
```

Modes:

- `open`: default. `--author`, `CFG_AUTHOR`, git email, or OS user is recorded.
  This is attribution, not authentication.
- `authenticated`: mutating cfgit operations require a verified identity. Users
  may still hold DB write credentials; bypass is detected by drift.
- `enforced`: same cfgit-side verified identity, intended for environments where
  database write credentials are also locked down to cfgit or CI.

Sources:

- `token`: cfgit reads the private human token from `token_env`, hashes the full
  value with SHA-256, and compares it to configured token hashes. Humans can use
  memorable private strings, but only the full hash is proof.
- `db_principal`: cfgit asks the adapter for the authenticated database principal.
  Postgres uses `current_user`; Mongo uses `connectionStatus` or the URI username
  when available.

The short fingerprint is display-only. It appears in `cfg whoami` and history
metadata so humans can distinguish identities; cfgit never accepts that short
value as authentication.

Generate a token hash without putting the token in shell history:

```bash
printf '%s' 'imkanyewest' | cfg identity-hash --stdin
```

## Connections

`[connections]` configures impact summaries and optional LLM narration.

```toml
[connections]
enabled = false
ai_provider = "claude"
share_with_ai = []
warn_level = "none"
links = [
  { field = "phase_contract", means = "contract other records may rely on" },
  { field = "tools", means = "shared tool list" },
]
```

Fields:

- `enabled`: reserved for deeper impact workflows.
- `ai_provider`: provider for `cfg impact --llm` (`claude`, `openai`, or `gemini`). There is
  no default: narration sends record data to the provider, so with neither this nor
  `--provider` set, `--llm` is refused with a message saying so.
- `share_with_ai`: allowlist for LLM egress. Entries may be exact record ids
  (`agent_configs:agent_planner`), collection wildcards (`agent_configs:*`), or
  `*`.
- `warn_level`: reserved for future pre-save checks.
- `links`: field hints used by deterministic impact summaries.

## Author

```toml
[author]
from = "git"
```

Open-mode author resolution:

1. `--author`
2. `CFG_AUTHOR`
3. `git config user.email`
4. local OS user

In `authenticated` or `enforced` identity mode, `--author` is only a hint. If it
does not match the verified token or database principal identity, cfgit refuses
the operation.
