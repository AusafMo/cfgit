# Publishing

cfgit publishes two Python distributions:

- `cfgit`: Git-style history, diff, drift detection, branch/PR review, and
  rollback for live database records without migrating or owning the datastore.
- `cfgit-impact`: deprecated since 0.6. Impact analysis is built into `cfgit`; this
  package only re-exports `cfg.impact` under the old `cfg_impact` names so existing
  installs and imports keep working. Publish it for the 0.6.x line, then drop the
  `publish-cfgit-impact` job.

## One-Time PyPI Setup

Create both projects on PyPI and configure Trusted Publishing for this repository.

For `cfgit`:

- Owner: `AusafMo`
- Repository: `cfgit`
- Workflow: `publish.yml`
- Environment: `pypi-cfgit`

For `cfgit-impact`:

- Owner: `AusafMo`
- Repository: `cfgit`
- Workflow: `publish.yml`
- Environment: `pypi-cfgit-impact`

The workflow uses PyPI OpenID Connect, so no PyPI API token is stored in GitHub
Secrets.

## Local Build Check

From the repository root:

```bash
python -m pip install -U build twine
rm -rf dist plugins/cfg_impact/dist
python -m build
python -m twine check dist/*
cd plugins/cfg_impact
python -m build
python -m twine check dist/*
```

## Clean Install Smoke

```bash
python -m venv /tmp/cfgit-publish-smoke
/tmp/cfgit-publish-smoke/bin/python -m pip install \
  "$(ls dist/cfgit-*.whl)[mcp]" "$(ls plugins/cfg_impact/dist/cfgit_impact-*.whl)"
/tmp/cfgit-publish-smoke/bin/cfg --help
/tmp/cfgit-publish-smoke/bin/python -c 'import cfg.impact.overview, cfg.mcp.server, cfg_impact; print("imports ok")'
```

## Publish

Bump `version` in `pyproject.toml`, `plugins/cfg_impact/pyproject.toml`,
`plugins/cfgit/.claude-plugin/plugin.json` (the Claude Code and Codex plugin; both cache plugins by that version) and
`packaging/claude-desktop/manifest.json` + `pyproject.toml` (the Claude Desktop bundle, which the
publish workflow packs and attaches to the GitHub release as `cfgit.mcpb`) in the release PR.

After Trusted Publishing is configured on PyPI, publish by creating a GitHub
release from a tag:

```bash
git checkout main
git pull origin main
git tag vX.Y.Z
git push origin vX.Y.Z
gh release create vX.Y.Z --title "vX.Y.Z" --notes-file release-notes.md
```

The release triggers `.github/workflows/publish.yml`, which publishes `cfgit`
first and the `cfgit-impact` shim second.

## Install

```bash
pip install cfgit
pip install 'cfgit[mongo]'
pip install 'cfgit[postgres]'
pip install 'cfgit[mongo,postgres,mcp]'
```
