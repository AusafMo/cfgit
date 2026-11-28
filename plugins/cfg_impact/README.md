# cfgit-impact (deprecated)

Impact analysis is built into cfgit 0.6 and later: `cfg impact`, the `cfg rm` reference
check, `code_refs` scanning and opt-in LLM narration all work on a plain `pip install cfgit`,
with no extra dependencies.

This package now only re-exports `cfg.impact` under the old `cfg_impact` import names so
existing code keeps working for one release. It will not get new versions after 0.6.x.

## Upgrading

```bash
pip uninstall cfgit-impact
pip install -U 'cfgit>=0.6'
```

or, with pipx:

```bash
pipx uninject cfgit cfgit-impact
pipx upgrade cfgit
```

Then replace `from cfg_impact...` imports with `from cfg.impact...`. See
[UPGRADING.md](https://github.com/AusafMo/cfgit/blob/main/docs/UPGRADING.md).
