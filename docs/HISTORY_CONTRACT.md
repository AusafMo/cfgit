# History read contract

Tools built on cfgit (reports, dashboards, "who changed this and when") should read history
through this contract, not through the `history_collection` / `heads_collection` tables. Those
are cfgit's internal storage and their shape can change between versions; this contract does
not, within a `schema_version`. New fields may be added; removing or changing a field means a
new `schema_version`.

## Python

```python
import cfg

h = cfg.history(
    "feature_flags:new_router",
    config_file="~/.config/cfgit/aistudio.cfg.toml",  # or engine=<an open Engine>
    env="prod",
    limit=20,          # optional, newest first
    since="30d",       # optional: datetime, ISO date/time, or relative 7d / 12h
)

s = cfg.heads("feature_flags", config_file="...", env="prod")  # collection optional
```

`cfg.history(...)`:

```json
{
  "schema_version": 1,
  "env": "prod",
  "record": "feature_flags:new_router",
  "entries": [
    {
      "seq": 3,
      "oid": "0d84b0b1...",
      "parent_oid": "2ed7e94c...",
      "op": "commit",
      "author": "ops@example.com",
      "identity": {"author": "ops@example.com", "verified": true, "...": "..."},
      "recorded_at": "2026-11-28T10:12:03.120000+00:00",
      "message": "enable for abc123",
      "tags": ["release-x"],
      "changes": [
        {"path": "orgs", "op": "change", "before": ["a"], "after": ["a", "abc123"]}
      ]
    }
  ]
}
```

- `entries` are newest first.
- `op` is one of `import`, `commit`, `merge`, `restore`, `adopt`, `add`, `delete`.
- `changes` is the field-level diff against the previous version. `op` is `add`, `remove`
  or `change`; nested fields use dotted paths. A change of type only adds
  `"type_change": "datetime -> str"`. Fields in the collection's `ignore_*` settings are left out.
  The first version, and the first version after a delete, diff against an empty doc (all
  `add`); a `delete` entry shows every field as `remove`.
- `secret_fields` never appear: they are stripped before history is written.
- Datetimes are ISO-8601 strings with an explicit UTC offset (`+00:00`) on every backend.

`cfg.heads(...)`:

```json
{
  "schema_version": 1,
  "env": "prod",
  "records": [
    {
      "collection": "feature_flags",
      "record_id": "new_router",
      "state": "clean",
      "seq": 3,
      "oid": "0d84b0b1...",
      "last_changed_at": "2026-11-28T10:12:03.120000+00:00"
    }
  ]
}
```

`state` is one of `clean`, `changed_outside_cfgit`, `new` (live but untracked), `missing` (history
but no live doc, removed outside cfgit), `deleted` (removed with `cfg rm`), `not_found`.
`last_changed_at` is when the current version took effect, so "how long has this record been
in its current state" is `now - last_changed_at`.

## CLI and MCP

`cfg log <record> --json [-n N] [--since 30d|2026-11-01|<ISO datetime>]` and the `cfg_log` MCP
tool return the same entries (as a list), with the internal row fields alongside. Only the
fields listed above are part of the contract.

`cfg status --json` rows include `last_changed_at`.
