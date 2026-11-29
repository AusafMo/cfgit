# Agents, MCP, and Impact

cfgit is designed for humans and AI coding agents to use the same operation
surface.

## Agent rule

Do not write directly to the database when cfgit can perform the mutation. Use
cfgit so drift, history, and rollback remain coherent.

Recommended agent flow:

1. `cfg_status` (and `cfg_whoami` once, to confirm env, database and identity)
2. `cfg_diff` if there is drift
3. Preview the change: `dry_run=true` on `cfg_set` / `cfg_commit` (also on a branch) /
   `cfg_promote` / `cfg_rm` / `cfg_restore` / `cfg_import` / `cfg_adopt` / `cfg_pr_merge` /
   `cfg_branch_delete`. A preview writes nothing and
   returns the field-level delta plus `impact`: the other records and the code
   (`file:line`, from the collection's `code_refs`) that reference the record. For the
   full report (risk level, categories, optional LLM narration) on a change you haven't
   made yet, call `cfg_impact(record, doc_json=<the proposed doc>)`.
4. Write: `cfg_set` for a partial edit, or `cfg_show(ref="=live")` → edit that doc →
   `cfg_commit(doc_json, expected_live_oid=<oid from show>)` for a whole document.
5. `cfg_status` again

Without `doc_json`, `cfg_impact` compares two stored refs (by default `=HEAD` to
`=live`, i.e. drift).

If status is `changed_outside_cfgit`, do not commit over it. Diff it, explain it,
then ask whether to keep it (`cfg_adopt`) or throw it away
(`cfg_restore(record, ref="=HEAD", discard_drift=true)`; the discarded doc is kept in
the history entry's `meta.discarded_drift`).

### Rules the MCP server enforces

- **Unknown arguments are rejected.** A tool without `dry_run` (e.g. `cfg_pr_merge`)
  errors if you pass one, instead of silently doing the real thing.
- **`message` is required** on `cfg_commit`, `cfg_bulk_commit`, `cfg_set`, `cfg_add`,
  `cfg_rm` and `cfg_promote`; `cfg_restore`, `cfg_adopt` and `cfg_import` have defaults
  ("restore", "adopt drift", "initial import"), but pass a real reason: it is the history
  entry's message.
- **A date-looking string on a new field** is written as text and the result carries a
  `warnings` entry; send `{"$date": ...}` for a date.
- **`cfg_commit` replaces the whole record.** A `doc_json` that leaves out fields live
  has is refused with state `fields_removed` unless `allow_remove_fields=true`.
  `expected_live_oid` is required: pass the `oid` from the `cfg_show(ref="=live")` you
  edited (or `null` only to overwrite deliberately without reading).
- **Types travel as Extended JSON.** `cfg_show` and `cfg_export` return
  `{"$date": ...}`, `{"$numberDecimal": ...}`, `{"$oid": ...}`; send them back that
  way. A plain string over a stored date is refused (`type_change_blocked`).
- **`cfg_promote` with the default `ref="=live"` refuses a drifted source**
  (`source_drifted`): adopt it in the source env first, or promote a recorded `@<seq>`.
- **`cfg_tag` refuses a name that already exists** unless `force=true`, so a rollback
  point is never moved by accident. `cfg_tag` with no `name` lists the existing tags.
- **Tool hints:** every tool carries MCP annotations (`readOnlyHint`, `destructiveHint`,
  `idempotentHint`, `openWorldHint`) and a title, so a client can tell reads from writes
  before calling.
- **A system restore never deletes.** Records created after the tag / `as_of` point
  are reported (`not_in_tag` / `did_not_exist`) and left live.

For coupled multi-record edits, prefer one `cfg_bulk_commit` call over several
independent `cfg_commit` calls. It preflights every target first, so a known drift
or secret-policy failure blocks the whole batch before any record is written.
If it returns `blocked`, nothing was applied. If it returns `partial`, inspect
`results`, `failed`, and `pending` before continuing.

For branch review flows, remember that branch commits and PR creation write only
cfgit refs. `cfg_pr_merge` is the runtime mutation. For multi-record PRs it
preflights every touched record, requires adapter batch atomicity, and commits or
rolls back all runtime records, canonical heads/history, and the PR status
together. If the MCP envelope returns `stale`, `changed_outside_cfgit`, or
`atomicity_unavailable`, stop and inspect the reported drift, main-head movement,
or adapter capability before retrying.

## Agent Identity

In `authenticated` or `enforced` environments, run the agent process with its own
private token:

```bash
export CFGIT_IDENTITY_TOKEN='agent-private-string'
cfg whoami
```

Configure only the token hash in `.cfg.toml`, mapped to an agent author such as
`codex-agent@example.com`. The MCP `author` argument is only a hint in verified
modes; cfgit refuses it if it does not match the token or DB principal identity.

For real human or agent setup secrets, prefer local hashing:

```bash
printf '%s' 'agent-private-string' | cfg identity-hash --stdin
```

The MCP server also exposes `cfg_identity_hash` for setup convenience, but tool
inputs may be visible to the MCP client. Do not send real production identity
tokens through MCP unless that client/session is trusted for secrets.

## MCP server

Install the MCP extra, or run it with `uvx` without installing:

```bash
pip install 'cfgit[mcp,mongo,postgres]'          # then the server command is: cfg-mcp
uvx --from 'cfgit[mcp,mongo,postgres]' cfg-mcp   # no install
```

The server finds `.cfg.toml` from `CFG_CONFIG`, else by walking up from its working
directory. GUI-launched clients often start it elsewhere, so set `CFG_CONFIG` to an
absolute path. Client setup:

- **Claude Code in VS Code:** `vscode://anthropic.claude-code/install-plugin?plugin=cfgit&marketplace=AusafMo/cfgit`
  opens the plugin dialog with cfgit selected.
- **Claude Code (plugin, includes the skill):**
  `/plugin marketplace add AusafMo/cfgit`, then `/plugin install cfgit@cfgit`.
- **Claude Code (server only):**
  `claude mcp add --transport stdio --env CFG_CONFIG=/abs/path/.cfg.toml cfgit -- uvx --from 'cfgit[mcp,mongo,postgres]' cfg-mcp`
  (add `--scope project` to share it through `.mcp.json`).
- **Codex (plugin, includes the skill):** `codex plugin marketplace add AusafMo/cfgit`, then
  `codex plugin add cfgit@cfgit` (or open `codex://plugins/install/cfgit?marketplace=cfgit` in the
  ChatGPT desktop app). All install options, with buttons: https://ausafmo.com/cfgit.html#install
- **Codex CLI (server only):** `codex mcp add cfgit --env CFG_CONFIG=/abs/path/.cfg.toml -- uvx --from 'cfgit[mcp,mongo,postgres]' cfg-mcp`,
  or in `~/.codex/config.toml`:

  ```toml
  [mcp_servers.cfgit]
  command = "uvx"
  args = ["--from", "cfgit[mcp,mongo,postgres]", "cfg-mcp"]
  env = { CFG_CONFIG = "/abs/path/.cfg.toml" }
  ```

- **Cursor:** the "Add to Cursor" button in the README, or the same stdio config below.
- **Claude Desktop:** download `cfgit.mcpb` from the
  [latest release](https://github.com/AusafMo/cfgit/releases/latest) and open it (or Settings →
  Extensions → Install Extension). It asks for your `.cfg.toml`; the app runs the server with `uv`.
- **VS Code / others:** any stdio MCP config with
  `{"command": "uvx", "args": ["--from", "cfgit[mcp,mongo,postgres]", "cfg-mcp"], "env": {"CFG_CONFIG": "/abs/path/.cfg.toml"}}`
  (VS Code: `code --add-mcp '{"name":"cfgit","command":"uvx","args":["--from","cfgit[mcp,mongo,postgres]","cfg-mcp"]}'`).

The server is pinned to the `.cfg.toml` it started with: a tool call passing a different
`config_file` is refused, so one argument can't point it at another database. Set
`CFGIT_MCP_ALLOW_CONFIG_OVERRIDE=1` in the server's env to allow it.

On connect the server sends instructions (refs, Extended JSON, the read → commit loop,
dry runs, drift) that most clients show the model automatically.

Every tool returns one envelope:

```json
{
  "status": "ok | dirty | error | commit_unknown | ...",
  "code": 0,
  "message": "",
  "data": {},
  "state": "committed | would_commit | changed_outside_cfgit | stale_base | fields_removed | ...",
  "next": {"why": "...", "remedy": "...", "commands": ["cfg ..."]}
}
```

`status` and `state` are authoritative; branch on them. A refusal is a normal result,
not an MCP error (MCP-level errors mean invalid arguments). `next` is present when the
outcome needs action: `next.actions` lists ready tool calls (`{"tool": "cfg_restore", "args":
{...}, "writes": true}`), and `next.commands` the same in CLI spelling (refs quoted, so they
paste into zsh). Both name the env the remedy applies to (after a promote, the target env).
An action with `"writes": true` is a suggestion: preview it with `dry_run` and confirm with the
user before running it. Every write to an env with `needs_approval = true` returns a
`warnings` entry saying so.
`commit_unknown` means the database lost the commit acknowledgement and cfgit could not
read back whether it landed: check `cfg_log` for the `seq` in `data.records` before
retrying.

Tools:

- Look: `cfg_whoami`, `cfg_status`, `cfg_doctor`, `cfg_diff`, `cfg_impact`, `cfg_show`,
  `cfg_log`, `cfg_recent_history`, `cfg_export`, `cfg_fsck`
- Write: `cfg_set`, `cfg_commit`, `cfg_bulk_commit`, `cfg_add`, `cfg_rm`, `cfg_adopt`,
  `cfg_restore`, `cfg_promote`, `cfg_import`, `cfg_tag`, `cfg_init`
- Branches and PRs (when `[branches] enabled`): `cfg_branch_list`, `cfg_branch_create`,
  `cfg_branch_delete`, `cfg_branch_diff`, `cfg_branch_log`, `cfg_pr_create`,
  `cfg_pr_list`, `cfg_pr_show`, `cfg_pr_close`, `cfg_pr_merge` (the only one that writes
  runtime)
- Setup: `cfg_identity_hash`, `cfg_check_update`

`cfg_impact` accepts `against` as either a list of `collection:id` strings or a
comma/space-separated string when narration should be scoped to selected records.
`cfg_bulk_commit` accepts `items` as either a structured list
(`[{record, doc}]`), a mapping (`{"collection:id": doc}`), or a JSON string in
either shape. `cfg_commit` and `cfg_add` take `doc_json` as an object or a JSON string.

If `cfg_log`, `cfg_show`, or a diff/impact path returns `bad_config` saying
history exists under another env, the same history store has been opened under a
different env name. Switch to the env named in the message or fix `.cfg.toml`
before mutating anything.

## Portable skill

The skill file is:

```text
skills/cfgit/SKILL.md
```

It is intentionally plain. It tells a coding agent how to inspect first, branch on
drift, avoid raw database writes, use JSON output, and treat verified identity
as token/DB-principal based rather than author-string based.

## Impact

Impact analysis is built into cfgit (no extra install; the old `cfgit-impact` plugin is
deprecated). Deterministic impact:

```bash
cfg impact agent_configs:agent_planner --json
```

LLM narration:

```bash
cfg impact agent_configs:agent_planner --llm --json
```

Scoped narration:

```bash
cfg impact agent_configs:agent_planner --against agent_configs:critic --llm --json
```

Provider config:

```toml
[connections]
ai_provider = "claude"
```

Supported providers:

- `claude`, using `ANTHROPIC_API_KEY`
- `openai`, using `OPENAI_API_KEY`
- `gemini`, using `GEMINI_API_KEY` or `GOOGLE_API_KEY`

The impact engine calls a provider-agnostic `narrate()` or `complete()` method.
Provider selection is done by `cfg.impact.providers.factory.ImpactProviderFactory`.
Providers are called over the Python standard library (no vendor SDK or HTTP client), and
provider code is imported only when narration is requested.
