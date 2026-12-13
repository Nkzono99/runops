---
name: python-package-refactor
description: "Refactor the structure of the runops Python package without changing behavior: module layout, import boundaries, circular imports, large-module decomposition, pyproject packaging. Bundles scripts for an API-surface snapshot and a gate plan. Use when asked to reorganize or split modules, clean up dependency boundaries, or prepare a refactoring PR (構成の整理、module 分割、リファクタ). Not for bug fixes or edits inside one function."
---

# Python package refactor

A refactor here changes structure and keeps behavior. Work in small batches and verify each one before the next.

## What has to stay the same

runops is CLI-first. The contract is what users, projects and simulator packages see:

- the `runo` CLI: command names, options, exit codes (0 / 1 / 2) and the output the tests assert;
- file formats: `runops.toml`, `case.toml`, `manifest.toml` (unknown fields are kept), the generated `job.sh`
  (`tests/golden/`) and `.runops/skills.lock`;
- the adapter contract in `docs/adapter.md` and the names exported by `src/runops/adapters/__init__.py`
  (released simulator packages do `from runops.adapters import toml_override`);
- the layer rules in `.claude/rules/architecture.md`.

Every other module path is internal. Move or remove it without a compatibility shim, and move the tests' imports
and monkeypatch targets with it while keeping their assertions. One known outside user of internal paths is
GRAIN's `tools/check_runops.py` (as of 2026-12: `runops.cli.main`, `config.load_config`, `manifest.Manifest`,
`ops.sync.sync_run`, `project.Project`, `slurm.CommandResult`); say so in the report when one of these moves.

Runtime dependencies, the build backend, supported Python versions and the items above change only when the
request asks for it.

## Scripts

`scripts/` holds standard-library tools. Run them with `uv run python` (the system `python3` on KUDPC is too old
for them) and write their reports outside the repository. Before the first edit:

```bash
uv run python .agents/skills/python-package-refactor/scripts/inspect_python_package.py --root . --format markdown
uv run python .agents/skills/python-package-refactor/scripts/api_surface_snapshot.py snapshot --root . --output /tmp/api-before.json
uv run python .agents/skills/python-package-refactor/scripts/refactor_quality_gate.py plan --root .
```

After each batch:

```bash
uv run python .agents/skills/python-package-refactor/scripts/api_surface_snapshot.py snapshot --root . --output /tmp/api-after.json
uv run python .agents/skills/python-package-refactor/scripts/api_surface_snapshot.py compare /tmp/api-before.json /tmp/api-after.json
uv run python .agents/skills/python-package-refactor/scripts/refactor_quality_gate.py run --root . --output /tmp/refactor-gates.json
```

- `inspect_python_package.py`: layout, detected tools, syntax errors, import-graph hints, large-module hotspots.
- `api_surface_snapshot.py`: static snapshot of public names and a before/after comparison; it does not import
  the package. The "before" snapshot cannot be taken after editing. It reports every moved internal name as a
  removal: expected for internal modules, a regression under `runops.adapters`.
- `refactor_quality_gate.py`: `plan` lists and `run` runs a generic stack (inspect, snapshot, import smoke,
  pytest, ruff check, mypy, `git diff --check`).
- `import_smoke.py`: imports the top-level package in a subprocess.

The gates that decide are those of the `check` skill; the scripts add the snapshot and the import smoke to them.

## Procedure

1. Baseline before editing: `git status --short`, the three commands above and the `check` gates. Keep failures
   that exist before the refactor apart from those it introduces.
2. Write the plan before editing: goal and non-goals, files to touch, expected contract impact (none,
   compatible, or intentionally breaking, and which surface), gates to run.
3. Edit one batch, then run the targeted tests and the snapshot comparison. Add characterization tests first
   where the behavior being moved has none.
4. Finish with the `check` gates and report: what moved, contract impact, each command with its result (say
   whether the tests were targeted or the full suite), gates that could not run and why, remaining risk.
   `references/verification.md` has a report template with the labels READY / READY WITH CAVEATS / BLOCKED.

## References

Read only the one that matches the work:

- `references/refactor-playbook.md`: module decomposition, circular imports, dependency direction.
- `references/api-compatibility.md`: what counts as public, re-export shims, entry points, deprecation.
- `references/verification.md`: which gates for which change, baseline handling, report template.
- `references/packaging-modernization.md`: `pyproject.toml`, package discovery, package data.
- `references/anti-patterns.md`: refactor failures to avoid.
