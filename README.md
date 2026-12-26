# security-notebook-tools

KQL helpers for Jupyter notebooks: run queries against Microsoft Sentinel (Log Analytics) and
Azure Data Explorer (Kusto) and get pandas DataFrames back.

Key features:

- Run KQL on Sentinel or Azure Data Explorer and get a pandas DataFrame, with a time range, result
  caching and batch runs.
- Cost guard: rejects Sentinel queries that could read tables billed per GB scanned (best effort).
- Redacted log file, and notebook helpers to show, chart, pivot, merge and compare results.
- Authentication only through the Azure CLI; no secrets are stored.

## Install

Requires Python 3.14 or newer and the [Azure CLI](https://learn.microsoft.com/cli/azure/) signed in
with `az login`. The package is not on PyPI; install a release from GitHub:

```sh
uv add git+https://github.com/evictedcucumber/security-notebook-tools@v17.1.2
```

Extras: `notebook` (`ipykernel`) and `charts` (Plotly, for `render_dataframe`), for example
`"security-notebook-tools[charts] @ git+https://github.com/evictedcucumber/security-notebook-tools@v17.1.2"`.

Pip, a commit SHA (the strictest pin), `main` and an editable checkout are covered in
[docs/notebook-setup.md](docs/notebook-setup.md#install-variants).

## Quick start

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

For Azure Data Explorer, and for finding the values and loading a `.env` file, see
[docs/notebook-setup.md](docs/notebook-setup.md). The functions are in the
[API reference](docs/api.md). The cost guard is a best-effort check, not a guarantee: read
[docs/cost-guard.md](docs/cost-guard.md) first.

## Development

`nix develop` provides Python 3.14, uv, just and lefthook, and installs the dependencies and git
hooks. Flakes only see git-tracked files, so `git add` new files first.

```sh
nix develop -c just check   # lint and tests; `just --list` shows the rest
```

Lefthook runs lint before a commit, and tests and build before a push. Contributor notes are in
[CLAUDE.md](CLAUDE.md).

## Documentation

- [docs/api.md](docs/api.md): the functions, environment variables, time ranges, caching and errors.
- [docs/logging.md](docs/logging.md): logging, debug output and notebook outputs.
- [docs/cost-guard.md](docs/cost-guard.md): security model and the Sentinel cost guard.
- [docs/notebook-setup.md](docs/notebook-setup.md): Jupyter and VS Code setup.
- [CHANGELOG.md](CHANGELOG.md): release notes.

## License

MIT. See [LICENSE](LICENSE).
