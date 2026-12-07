# security-notebook-tools

KQL helpers for Jupyter notebooks: run queries against Microsoft Sentinel (Log Analytics) and
Azure Data Explorer (Kusto) and get pandas DataFrames back.

Prerequisites:

- Python 3.14 or newer.
- The [Azure CLI](https://learn.microsoft.com/cli/azure/) signed in with `az login`.
  Authentication uses the Azure CLI credential only.
- Read access to the Sentinel workspace and/or ADX database you want to query. For Sentinel you
  also need `Microsoft.OperationalInsights/workspaces/tables/read` and
  `Microsoft.OperationalInsights/workspaces/savedSearches/read` on the workspace (for example
  the Log Analytics Reader role), which the cost guard uses (see [docs/cost-guard.md](docs/cost-guard.md)).

## Install

The package is not on PyPI. Install it from GitHub or a local checkout.

Into a uv-managed project:

```sh
# A full commit SHA (recommended, especially in sensitive environments; see docs/cost-guard.md)
uv add git+https://github.com/evictedcucumber/security-notebook-tools@<full-commit-sha>

# A specific release (less strict: tags can be moved)
uv add git+https://github.com/evictedcucumber/security-notebook-tools@v15.1.0

# Latest main (least strict: whatever main is at install time)
uv add git+https://github.com/evictedcucumber/security-notebook-tools

# Local checkout, editable (changes to the source apply without reinstalling)
uv add --editable ../security-notebook-tools
```

With pip (append `@<full-commit-sha>` to pin it):

```sh
pip install git+https://github.com/evictedcucumber/security-notebook-tools
```

To register a Jupyter kernel from the project's environment, add the `notebook` extra
(it installs `ipykernel`): `uv add "security-notebook-tools[notebook] @ git+https://github.com/evictedcucumber/security-notebook-tools"`.
See [docs/notebook-setup.md](docs/notebook-setup.md) for kernel and VS Code setup.

Charts (`render_dataframe`) need Plotly, an optional extra:
`uv add "security-notebook-tools[charts] @ git+https://github.com/evictedcucumber/security-notebook-tools"`
or `pip install "security-notebook-tools[charts] @ git+https://github.com/evictedcucumber/security-notebook-tools"`.

## Import and quick start

The public API is these names, all importable from the top-level package:

```python
from security_notebook_tools import (
    exec_query,
    exec_query_file,
    exec_query_replace,
    exec_query_runs,
    exec_batch_query,
    display_dataframe,
    display_dataframe_by,
    display_dataframes,
    pivot_dataframe,
    merge_dataframe,
    transpose_dataframe,
    compare_performance,
    render_dataframe,
    render_dataframes,
    clear_cache,
)
```

Submodules (`security_notebook_tools._query` and so on) are private; do not import from them.

Importing the package has two side effects: it attaches the `notebooks.log` handler to the `azure`
loggers, and in IPython it replaces the HTML formatter for every pandas DataFrame so that
`display(df)` shows a row count above the table. See [docs/logging.md](docs/logging.md) and
[docs/api.md](docs/api.md#row-count).

A minimal notebook:

```sh
az login
```

```python
import os

from security_notebook_tools import exec_query

os.environ["SENTINEL_WORKSPACE_ID"] = "<workspace-id>"  # or load from a .env file
os.environ["SENTINEL_SUBSCRIPTION_ID"] = "<subscription-id>"  # for the cost guard
os.environ["SENTINEL_RESOURCE_GROUP"] = "<resource-group>"
os.environ["SENTINEL_WORKSPACE_NAME"] = "<workspace-name>"

df = exec_query("SigninLogs | take 100")  # last 1 day by default
df.head()
```

Instead of setting variables in a cell, put them in a `.env` file (copy
[.env.example](.env.example)) and let VS Code load it into the kernel; see
[docs/notebook-setup.md](docs/notebook-setup.md), which also shows how to look up every value with
the Azure CLI.

## Configuration

| Env var | Used for | Required |
| --- | --- | --- |
| `AZURE_TENANT_ID` | Tenant passed to `AzureCliCredential` | No (defaults to the CLI's current tenant) |
| `SENTINEL_WORKSPACE_ID` | Sentinel / Log Analytics workspace ID (the GUID) | For `target="sentinel"` (the default) |
| `SENTINEL_SUBSCRIPTION_ID` | Azure subscription ID (GUID) of the workspace; the cost guard builds the workspace's ARM resource ID from this and the next two | For `target="sentinel"` (the default) |
| `SENTINEL_RESOURCE_GROUP` | Resource group name of the workspace | For `target="sentinel"` (the default) |
| `SENTINEL_WORKSPACE_NAME` | Log Analytics workspace name (not the ID); must be the same workspace as `SENTINEL_WORKSPACE_ID` | For `target="sentinel"` (the default) |
| `ADX_CLUSTER_URI` | ADX cluster URI, or the URL of one Sentinel workspace (see [the workspace URL](docs/api.md#environment-variables)) | For `target="adx"` |
| `ADX_DATABASE` | ADX database; not needed on a workspace URL | For `target="adx"` on a cluster |

Do not load a `.env` you do not trust; see [docs/cost-guard.md](docs/cost-guard.md#security).

Env vars are read on every call, so changing `os.environ` in a cell takes effect on the next
query. Clients are created on first use and reused. Every value can be looked up with the Azure
CLI; see "Find the values with the Azure CLI" in [docs/notebook-setup.md](docs/notebook-setup.md).

## Usage

```python
from datetime import datetime, timedelta
from security_notebook_tools import exec_query, exec_query_file, display_dataframe_by

# Sentinel is the default target.
df = exec_query("SigninLogs | take 100")  # no time filter -> last 1 day
df = exec_query("SigninLogs | where TimeGenerated > ago(7d)")  # time filter in the KQL
df = exec_query("SigninLogs | take 100", timedelta(days=7))  # explicit range
df = exec_query("SigninLogs | take 100", (datetime(2026, 10, 1), datetime(2026, 10, 2)))

# Azure Data Explorer (timespan isn't supported; filter on time in the KQL).
df = exec_query("Events | take 100", target="adx")
df = exec_query(".show tables", target="adx")  # only .show commands are allowed

df = exec_query_file("queries/failed_signins.kql")  # KQL from a .kql file
df = exec_query_file("queries/failed_signins.kql", append="| sample 10")  # plus extra KQL

# One table per ResultType, each showing its 10 users with the most sign-ins.
df = exec_query("SigninLogs | summarize n = count() by ResultType, UserPrincipalName")
display_dataframe_by(df, "ResultType", sort_by="n", ascending=False, head=10)
```

`exec_query` returns the first result table as a DataFrame (empty if there is none); Sentinel
datetime columns are UTC-aware. A partial Sentinel result (some data and an error) emits a warning,
returns the data received and sets `df.attrs["partial"]` to True; pass `raise_on_partial=True` to
raise `PartialResultError` instead. `exec_query_file` takes the same arguments and runs the text
of a `.kql` file. Rows older than a table's Analytics retention are in long-term retention, which
these queries cannot read. Full reference: [docs/api.md](docs/api.md), or `help(exec_query)` in a
notebook.

Further topics:

- Long periods: `exec_batch_query`, and ADX features on Sentinel data (a workspace URL as
  `ADX_CLUSTER_URI`): [docs/api.md](docs/api.md).
- The same query for several values, each swapped into a placeholder: `exec_query_replace`
  ([docs/api.md](docs/api.md)).
- Show or chart each result of those: `display_dataframes` and `render_dataframes`
  ([docs/api.md](docs/api.md)).
- Logging, `debug=True` and notebook outputs: [docs/logging.md](docs/logging.md).
- Security and the Sentinel cost guard: [docs/cost-guard.md](docs/cost-guard.md).

## Development

Python 3.14 (see `.python-version`). With Nix (flakes), `nix develop` provides Python and uv and
activates `.venv`; with direnv, `direnv allow` (uses `.envrc`). Every entry runs
`uv sync --locked --inexact --quiet` (packages installed by hand are kept), so the environment
follows `uv.lock`. `.envrc` reloads when `uv.lock` changes; re-run `direnv allow` whenever `.envrc` itself changes. Ruff comes
from the lock, not from Nix. Flakes only see git-tracked files, so `git add` new files first.
Without Nix, use plain uv:

```sh
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv build
```

Docstrings use Google style, checked by ruff's `D` rules. Contributor and AI-agent notes are in
[CLAUDE.md](CLAUDE.md); release notes in [CHANGELOG.md](CHANGELOG.md).

## Documentation

- [docs/api.md](docs/api.md): API reference (time range, batch, caching, profile, display, charts,
  pivot, merge, errors).
- [docs/logging.md](docs/logging.md): logging, debug output and notebook outputs.
- [docs/cost-guard.md](docs/cost-guard.md): security model and the Sentinel cost guard.
- [docs/notebook-setup.md](docs/notebook-setup.md): Jupyter and VS Code setup.

## License

MIT. See [LICENSE](LICENSE).
