# API reference

Every public function documents its arguments, return value and errors in its docstring: run
`help(name)` in a notebook. This page covers what spans several functions. The public API is
the names below, importable from `security_notebook_tools`; submodules are private.

| Function | Use it to | Details |
| --- | --- | --- |
| `exec_query` | Run KQL on Sentinel (default) or ADX and get a DataFrame | `help(exec_query)` |
| `exec_query_file` | Run the KQL in a `.kql` file | `help(exec_query_file)` |
| `exec_query_replace` | Run one query once per set of text replacements, one DataFrame each | `help(exec_query_replace)` |
| `exec_query_runs` | Run one query several times, profiled, to time it | `help(exec_query_runs)` |
| `exec_batch_query` | Run a query once per time window over a long period and merge the results | `help(exec_batch_query)` |
| `compare_performance` | Compare the query profiles of two or more queries | `help(compare_performance)` |
| `display_dataframe` | Show a result as a table formatted by KQL type | `help(display_dataframe)` |
| `display_dataframe_by` | Show one headed table per value of a column | `help(display_dataframe_by)` |
| `display_dataframes` | Show each DataFrame of a list with `display_dataframe` | `help(display_dataframes)` |
| `render_dataframe` | Draw the chart a query asked for with `\| render` (needs the `charts` extra) | `help(render_dataframe)` |
| `render_dataframes` | Draw the chart of each DataFrame of a list with `render_dataframe` | `help(render_dataframes)` |
| `pivot_dataframe` | One row per key, one column per value of another | `help(pivot_dataframe)` |
| `merge_dataframe` | Group DataFrames by key columns and aggregate | `help(merge_dataframe)` |
| `transpose_dataframe` | Swap rows and columns without aggregating | `help(transpose_dataframe)` |
| `clear_cache` | Forget cached results, clients, credentials and table plans | `help(clear_cache)` |

## Environment variables

Read on every call, so changing `os.environ` takes effect immediately. An empty variable counts
as unset; an invalid value raises `ConfigurationError` naming it.
[notebook-setup.md](notebook-setup.md) shows Azure CLI commands that print every value.

| Variable | Used for | Required |
| --- | --- | --- |
| `SENTINEL_WORKSPACE_ID` | Sentinel workspace ID (a GUID) | `target="sentinel"` |
| `SENTINEL_SUBSCRIPTION_ID` | Subscription ID (a GUID) of the workspace (used by the cost guard) | `target="sentinel"` |
| `SENTINEL_RESOURCE_GROUP` | Resource group name of the workspace (used by the cost guard) | `target="sentinel"` |
| `SENTINEL_WORKSPACE_NAME` | Log Analytics workspace name, not the ID; must be the workspace of `SENTINEL_WORKSPACE_ID` | `target="sentinel"` |
| `ADX_CLUSTER_URI` | ADX cluster URI (`https://<host>`), or the URL of one workspace (below) | `target="adx"` |
| `ADX_DATABASE` | ADX database; not needed on a workspace URL | `target="adx"` on a cluster |
| `AZURE_TENANT_ID` | Tenant for the Azure CLI credential (GUID or domain name) | No (the CLI's current tenant) |

The cluster URI must be a Kusto cluster (`*.kusto.windows.net` and the other Kusto domains). The
Sentinel data lake and the Log Analytics ADX proxy are rejected because they bill per GB
scanned.

**Workspace URL (the one exception).** Set `ADX_CLUSTER_URI` to
`https://adx.monitor.azure.com/subscriptions/<GUID>/resourcegroups/<group>/providers/microsoft.operationalinsights/workspaces/<name>`
(or the same path on `https://ade.loganalytics.io`) to run ADX-only KQL such as
`render anomalychart` on Sentinel data with `target="adx"`. Then `ADX_DATABASE` and the
`SENTINEL_*` variables are not used, every query passes the [cost guard](cost-guard.md#cost-guard)
(with the same permissions), and `.show` commands may be plain words only.

## Time ranges

For `target="sentinel"`, `exec_query` takes `timespan`: a `timedelta` (the period ending now), a
`(start, end)` tuple of datetimes, or a `(start, timedelta)` tuple (a naive datetime is UTC).
`target="adx"` rejects it; filter on time in the KQL.

| KQL has a time filter | `timespan` given | Result |
| --- | --- | --- |
| Yes | No | No API time range is sent |
| No | No | Last 1 day |
| No | Yes | `timespan` is used |
| Yes | Yes | Both apply (the narrower wins) and a warning is logged |

A query counts as filtered when a `where` or `filter` clause references `TimeGenerated`,
`Timestamp` or a time function such as `ago()` (or a `let` variable assigned from one). This is
a heuristic: a filter inside a stored function or saved query is not seen, so the 1-day default
is applied on top of it; pass `timespan` then. A filter anywhere in the query, even on one table
of a `join`, turns the default off for the whole query, so filter every table the query reads.

Rows older than a table's Analytics retention are in long-term retention, which these queries
cannot read; a warning says so when the range reaches back further.

## Caching

Query results are cached in memory (on by default) for `exec_query` and for each window of
`exec_batch_query`.

- Results are cached per signed-in Azure CLI account, so `az login` or `az account set` needs no
  `clear_cache()`. After a permission change, call `clear_cache()`.
- A relative range (a `timedelta`, including the default last 1 day) is fixed when the query first
  runs, so a repeat returns the data from then. Use absolute datetimes, `cache=False` for one
  call, or `clear_cache()` for current data.
- Failures and partial results are not cached. A hit sends no query.
- Each batch window is cached separately, so re-running `exec_batch_query` after a failure
  runs only the windows that are missing.

```python
df = exec_query("SigninLogs | take 100")  # runs the query
df = exec_query("SigninLogs | take 100")  # served from the cache
df = exec_query("SigninLogs | take 100", cache=False)  # runs again
```

## Row count

Once the package is imported in a notebook, `display(df)` (or `df` as the last expression of a
cell) shows the row count, such as `1,234 rows`, above the table. This applies to every
`pandas.DataFrame` in the kernel, because the package replaces IPython's HTML formatter for them;
outside IPython nothing changes. `display_dataframe` and `display_dataframe_by` show the count as
a caption of their own.

## Errors

Configuration problems (including a rejected cost guard query) raise `ConfigurationError`, a
`ValueError`. Failures of the service or the table-plan check raise `QueryError` or a subclass
whose message explains the cause and a hint. The exception classes are not exported: catch
`ValueError` or `Exception`. In a notebook, an escaping exception is shown as a card with the
message and a collapsed traceback; the cell still fails.

A partial Sentinel result (some data and an error) emits a warning, returns the data received
and sets `df.attrs["partial"]` to True (`exec_batch_query` also sets `attrs["partial_windows"]`).
Check it before relying on counts, or pass `raise_on_partial=True` to raise `PartialResultError`.

## Cost guard

Sentinel queries may only read Analytics-plan tables. The guard is a best-effort client-side
check, not a guarantee; see [cost-guard.md](cost-guard.md#limits) for what it refuses and its
limits.

## `__version__`

```python
import security_notebook_tools

security_notebook_tools.__version__  # "15.2.0"
```
