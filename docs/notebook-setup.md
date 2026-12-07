# Notebook setup (Jupyter and VS Code)

How to use `security-notebook-tools` from notebooks in your own (consumer) project. For
developing this repository itself, see the README and `.vscode/` in the repo.

## 1. Create a project and install the package

```sh
uv init --python 3.14 my-sec-notebooks
cd my-sec-notebooks
uv add git+https://github.com/evictedcucumber/security-notebook-tools@<full-commit-sha>
uv add --dev ipykernel
```

Pin to a full commit SHA, since tags can be moved and an install without a ref takes whatever
`main` is. A release tag also works, for example `@v15.0.0`. Other install options (editable
checkout, pip, the `notebook` extra that brings `ipykernel`) are in the
[README](../README.md#install).

## 2. Pick a kernel

**VS Code (simplest).** Open the `.ipynb`, click "Select Kernel", choose "Python Environments",
then the project's `.venv`. Install the Python and Jupyter extensions.

**Jupyter / other front ends.** Register the venv as a named kernel, then select it in the
kernel picker:

```sh
uv run python -m ipykernel install --user --name my-sec-notebooks --display-name "Security notebooks"
```

## 3. Authenticate and configure

```sh
az login
```

Set the variables listed in [api.md](api.md#environment-variables). For Sentinel, the
subscription, resource group and workspace name let the [cost guard](cost-guard.md#cost-guard)
read the workspace's table plans, so your identity needs
`Microsoft.OperationalInsights/workspaces/tables/read` and `.../savedSearches/read` on the
workspace (Log Analytics Reader includes both). If the plans cannot be read, queries are not
sent.

Put the variables in a `.env` file in the project root (copy
[.env.example](../.env.example) and add `.env` to `.gitignore`). VS Code loads it into notebook
kernels through `python.envFile` (below); restart the kernel after editing it. Jupyter outside
VS Code does not read it. Or set them with `os.environ[...] = ...` in a cell; they are read on
every call. Treat `.env` as trusted input; see [cost-guard.md](cost-guard.md#security).

### Find the values with the Azure CLI

Sign in, optionally to a specific tenant, and pick the subscription that holds your workspace:

```sh
az login                               # or: az login --tenant <tenant>
az account list -o table
az account set --subscription <name-or-id>
```

| Variable | Command |
| --- | --- |
| `AZURE_TENANT_ID` | `az account show --query tenantId -o tsv` |
| `SENTINEL_SUBSCRIPTION_ID` | `az account show --query id -o tsv` |
| `SENTINEL_RESOURCE_GROUP`, `SENTINEL_WORKSPACE_NAME` | `az monitor log-analytics workspace list --query "[].{name:name, resourceGroup:resourceGroup, customerId:customerId}" -o table` |
| `SENTINEL_WORKSPACE_ID` | `az monitor log-analytics workspace show -g <rg> -n <workspace-name> --query customerId -o tsv` |
| `ADX_CLUSTER_URI` | `az kusto cluster list --query "[].{name:name, resourceGroup:resourceGroup, uri:uri}" -o table`, or `az kusto cluster show -g <rg> -n <cluster> --query uri -o tsv` |
| `ADX_DATABASE` | `az kusto database list -g <rg> --cluster-name <cluster> --query "[].name" -o tsv` |
| `ADX_CLUSTER_URI` for one Sentinel workspace (instead of the two rows above; leave `ADX_DATABASE` unset) | `echo "https://adx.monitor.azure.com$(az monitor log-analytics workspace show -g <rg> -n <name> --query id -o tsv)"` |

- The `az kusto` commands need the `kusto` extension (`az extension add --name kusto`).
- Database names come back as `<cluster>/<database>`; use only the part after the slash.
- Fabric Eventhouse URIs (`*.kusto.fabric.microsoft.com`) are not listed by `az`. Copy the
  Query URI from the Fabric portal.
- The workspace URL runs ADX-only KQL on Sentinel data; see
  [api.md](api.md#environment-variables).

## 4. Run a query

```python
from security_notebook_tools import exec_query

df = exec_query("SigninLogs | take 100")
df.head()
```

A query that reads a non-Analytics table (or uses `search`, `union *`, saved functions and so on)
raises an error naming the reason and is not sent. What runs is logged to `notebooks.log` in the
project root (gitignore it); notebook files store their outputs, so see
[Notebook outputs](logging.md#notebook-outputs) before sharing one.

## VS Code workspace settings

`.vscode/settings.json` of a consumer project:

```json
{
  "python.defaultInterpreterPath": "${workspaceFolder}/.venv/bin/python",
  "python.envFile": "${workspaceFolder}/.env",
  "jupyter.notebookFileRoot": "${workspaceFolder}"
}
```

On Windows use `.venv/Scripts/python.exe` for the interpreter.

If you installed the package with `--editable` and are changing its source, run
`%load_ext autoreload` and `%autoreload 2` once at the top of the notebook to pick up edits
without restarting the kernel.
