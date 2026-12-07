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
# A full commit SHA (recommended)
uv add git+https://github.com/evictedcucumber/security-notebook-tools@<full-commit-sha>

# A specific release (less strict: tags can be moved)
uv add git+https://github.com/evictedcucumber/security-notebook-tools@v15.0.1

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

## Quick start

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

Importing the package attaches the `notebooks.log` handler (see [docs/logging.md](docs/logging.md))
and, in IPython, makes every displayed DataFrame show a row count above the table (see
[docs/api.md](docs/api.md#row-count)).

Sentinel queries may only read Analytics-plan tables. This cost guard is a best-effort
client-side check, not a guarantee; see [docs/cost-guard.md](docs/cost-guard.md#limits).

## Configuration

Set the four `SENTINEL_*` variables above (Sentinel is the default target), or
`ADX_CLUSTER_URI` and `ADX_DATABASE` for Azure Data Explorer. They are read on every call. Every
variable is described in [docs/api.md](docs/api.md#environment-variables), and
[docs/notebook-setup.md](docs/notebook-setup.md) shows how to look the values up with the Azure
CLI and load them from a `.env` file (copy [.env.example](.env.example)). Do not load a `.env`
you do not trust; see [docs/cost-guard.md](docs/cost-guard.md#security).

## Usage

Every function is documented in its docstring: run `help(exec_query)` in a notebook. The
functions are listed in [docs/api.md](docs/api.md).

## Development

With Nix, `nix develop` provides Python 3.14 and uv. Flakes only see git-tracked files, so
`git add` new files first. Contributor notes are in [CLAUDE.md](CLAUDE.md).

```sh
nix develop -c uv sync
nix develop -c uv run pytest
nix develop -c uv run ruff check . && nix develop -c uv run ruff format --check .
nix develop -c uv build
```

## Documentation

- [docs/api.md](docs/api.md): the functions, environment variables, time ranges, caching and errors.
- [docs/logging.md](docs/logging.md): logging, debug output and notebook outputs.
- [docs/cost-guard.md](docs/cost-guard.md): security model and the Sentinel cost guard.
- [docs/notebook-setup.md](docs/notebook-setup.md): Jupyter and VS Code setup.
- [CHANGELOG.md](CHANGELOG.md): release notes.

## License

MIT. See [LICENSE](LICENSE).
