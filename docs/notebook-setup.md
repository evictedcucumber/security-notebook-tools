# Notebook setup (Jupyter and VS Code)

How to use `security-notebook-tools` from notebooks in your own project. To develop this
repository, see the README.

## 1. Create a project and install the package

```sh
uv init --python 3.14 my-sec-notebooks
cd my-sec-notebooks
uv add --dev ipykernel
```

### Install variants

Pick one:

```sh
# A full commit SHA (recommended): the strictest pin
uv add git+https://github.com/evictedcucumber/security-notebook-tools@<full-commit-sha>

# A release: tags can be moved, so less strict
uv add git+https://github.com/evictedcucumber/security-notebook-tools@v17.1.1

# Latest main: whatever main is at install time
uv add git+https://github.com/evictedcucumber/security-notebook-tools

# Local checkout, editable: source changes apply without reinstalling
uv add --editable ../security-notebook-tools

# pip (append @<full-commit-sha> to pin)
pip install git+https://github.com/evictedcucumber/security-notebook-tools
```

For an editable install, run `%load_ext autoreload` and `%autoreload 2` once at the top of the
notebook to pick up edits without restarting the kernel.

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

Set the variables listed in [api.md](api.md#environment-variables). Sentinel also needs two
permissions; see [cost-guard.md](cost-guard.md#cost-guard).

Put the variables in a `.env` file in the project root (copy
[.env.example](../.env.example) and add `.env` to `.gitignore`). VS Code loads it into notebook
kernels through `python.envFile` (below); restart the kernel after editing it. Jupyter outside
VS Code does not read it. Or set them with `os.environ[...] = ...` in a cell. Only load a `.env`
you trust; see [cost-guard.md](cost-guard.md#security).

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

See the README quick start. See [cost-guard.md](cost-guard.md) for which queries are refused, and
[logging.md](logging.md) for the log and for stripping notebook outputs before sharing.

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
