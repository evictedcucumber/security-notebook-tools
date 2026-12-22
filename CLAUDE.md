# CLAUDE.md

Guide for AI agents working in this repository.

## Purpose

`security-notebook-tools` is a Python package (>=3.14) for running KQL against Microsoft
Sentinel and Azure Data Explorer from Jupyter notebooks and getting pandas DataFrames back.
Version 17.1.0. MIT licence.

## Layout

- `src/security_notebook_tools/`: the package. Every module is private (`_query.py`, `_batch.py`,
  `_agg.py`, `_pivot.py`, `_merge.py`, `_transpose.py`, `_log.py`, `_config.py`, `_timerange.py`, `_sentinel.py`,
  `_adx.py`, `_auth.py`, `_exceptions.py`, `_errors.py`, `_kql.py`, `_tablepolicy.py`, `_format.py`,
  `_render.py`, `_profile.py`, `_profile_render.py`, `_compare.py`, `_error_display.py`, `_util.py`).
- `_kql.py` (tokenizer) and `_tablepolicy.py` (ARM table-plan check) are the cost guard: Sentinel
  queries may only read Analytics-plan tables. They fail closed; treat any loosening as a
  security change and add a regression test for every bypass.
- Public API is only what `__init__.py` lists in `__all__`: `exec_query`, `exec_query_file`,
  `exec_query_replace`, `exec_query_file_replace`, `exec_query_runs`, `exec_batch_query`,
  `compare_performance`,
  `display_dataframe`, `display_dataframe_by`, `display_dataframes`, `render_dataframe`,
  `render_dataframes`, `pivot_dataframe`, `merge_dataframe`, `transpose_dataframe`, `clear_cache`
  (plus `__version__`).
  `tests/test_query.py::test_public_surface` pins it; changing the API means
  updating that test deliberately.
- `tests/`: pytest. `docs/`: `api.md`, `logging.md`, `cost-guard.md`, `notebook-setup.md`.
  `.vscode/`, `.env.example`: workspace config for this repo.

## Commands

The tools come from the Nix dev shell, so prefix with `nix develop -c`. Recipes are in the
`justfile` (`just --list`); lefthook runs lint on pre-commit and tests and build on pre-push.

```sh
nix develop -c just sync
nix develop -c just test
nix develop -c just lint
nix develop -c just build
```

Flakes only see git-tracked files; `git add` new files before relying on `nix develop`.

## Conventions

- Google-style docstrings of a line or two, enforced by ruff `D` rules (tests exempt). Line
  length 100.
  Ruff rules: E, F, I, UP, B, SIM, C4, D.
- No `print`. Log through child loggers of `security_notebook_tools` (for example
  `logging.getLogger("security_notebook_tools.sentinel")`). Everything at INFO and above goes to
  `notebooks.log` in the project root, redacted (`_log.py` documents the levels). DEBUG is never
  written there; it is shown, unredacted, in the notebook cell only for a call made with
  `debug=True`
  (`_log.debug_scope`, a `ContextVar`, opened by `public_call(debug=...)`; submit worker-thread
  jobs through `_log.in_current_context`, keep DEBUG-only work cheap). Never log KQL
  text at INFO and above (use `fingerprint`; raw details go in `logger.debug` companions), result values, env var values or headers; wrap dependency calls in
  `dependency_call`, public functions in `_errors.public_call`, and pass SDK messages through
  `redact_exception_text`.
- Environment variables are read on every call (`_config.py`), never at import time. Clients and
  credentials are cached, table plans for 5 minutes (`_tablepolicy.py`), and query results in
  `functools.lru_cache` functions in `_query.py` (on by default, `cache=False` per call).
  `clear_cache()` resets all of them; `tests/conftest.py` calls it around every test. A new
  cache must be cleared by `clear_cache()` too.
- The code is the source of truth for behaviour; keep docstrings, README and docs in line with it.

## Keeping docs in sync

Each fact lives in one place: the details of a public function (arguments, return value, errors,
examples) in its `docs/api.md` section, and a short summary in its docstring (`help()`). When the
public API changes, update in the same change its `docs/api.md` section, the docstring and
`CHANGELOG.md`, and any README or `docs/` line it makes wrong. Do not commit
unless asked; the release
commit before a merge into `main` is part of a merge you were asked for (see Versioning).

## Versioning

Semantic Versioning, judged against the public API (`__all__`, function signatures, raised
exception types, environment variables, `notebooks.log` location and format):

- MAJOR: anything that can break an existing notebook: a removed or renamed function, argument,
  flag or environment variable, a changed default or return shape, a newly raised error, or the
  cost guard rejecting queries it used to allow.
- MINOR: backward-compatible additions (a new function, a keyword argument with a default, a new
  flag).
- PATCH: bug fixes and internal, logging or docs changes that keep the documented behaviour.

Each change adds its entry under `## Unreleased` at the top of `CHANGELOG.md` (sections, in
order: Breaking, Added, Changed, Fixed, Security, Docs) and leaves the version alone. A release
renames `Unreleased` to `## X.Y.Z - YYYY-MM-DD`, picking the bump from the highest-ranked change
it contains (one bump per release, not per change), and updates every copy of the version in
the same commit (`chore(release): bump version to X.Y.Z`):

- `pyproject.toml` (`version`) and `uv.lock` (run `nix develop -c uv lock`)
- `src/security_notebook_tools/__init__.py` (`__version__`)
- `README.md` (install pin `@vX.Y.Z`)
- `docs/api.md` (`__version__` examples) and the `Version` line in this file
  (`tests/test_version.py` enforces the copies)

A merge into `main` is a release: when merging a branch whose `Unreleased` section has entries,
add the release commit to that branch first, without asking. Feature-branch commits never bump.
Breaking commits use `!` and a `BREAKING CHANGE:` footer.
