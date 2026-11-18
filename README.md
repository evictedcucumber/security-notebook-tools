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
  the Log Analytics Reader role), which the cost guard uses (see Security).

## Install

The package is not on PyPI. Install it from GitHub or a local checkout.

Into a uv-managed project:

```sh
# A full commit SHA (recommended, especially in sensitive environments; see Security)
uv add git+https://github.com/evictedcucumber/security-notebook-tools@<full-commit-sha>

# A specific release (less strict: tags can be moved)
uv add git+https://github.com/evictedcucumber/security-notebook-tools@v12.0.0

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
    exec_query_runs,
    exec_batch_query,
    format_dataframe,
    format_dataframe_by,
    pivot_dataframe,
    merge_dataframe,
    compare_performance,
    clear_cache,
)
```

Submodules (`security_notebook_tools._query` and so on) are private; do not import from them.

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
| `ADX_CLUSTER_URI` | ADX cluster URI, or the URL of one Sentinel workspace (see [ADX features on Sentinel data](#adx-features-on-sentinel-data)) | For `target="adx"` |
| `ADX_DATABASE` | ADX database; not needed on a workspace URL | For `target="adx"` on a cluster |

Env vars are read on every call, so changing `os.environ` in a cell takes effect on the next
query. Clients are created on first use and reused. Every value can be looked up with the Azure
CLI; see "Find the values with the Azure CLI" in [docs/notebook-setup.md](docs/notebook-setup.md).

## Usage

```python
from datetime import datetime, timedelta
from security_notebook_tools import exec_query

# Sentinel is the default target.
df = exec_query("SigninLogs | take 100")  # no time filter -> last 1 day
df = exec_query("SigninLogs | where TimeGenerated > ago(7d)")  # time filter in the KQL
df = exec_query("SigninLogs | take 100", timedelta(days=7))  # explicit range
df = exec_query("SigninLogs | take 100", (datetime(2026, 10, 1), datetime(2026, 10, 2)))

# Azure Data Explorer (timespan isn't supported; filter on time in the KQL).
df = exec_query("Events | take 100", target="adx")
df = exec_query(".show tables", target="adx")  # only .show commands are allowed

df = exec_query_file("queries/failed_signins.kql")  # KQL from a .kql file
```

`exec_query_file(path, timespan=None, *, ...)` takes the same arguments as `exec_query` and runs the
text of a `.kql` file (UTF-8, read on every call). A bad path or file raises `ConfigurationError`.

`exec_query(kql, timespan=None, *, target="sentinel", timeout=300, cache=True,
raise_on_partial=False, debug=False, profile=False)` returns the
first result table as a DataFrame (empty if the query returned no tables). Sentinel datetime
columns are UTC-aware. A partial Sentinel result (the service returned some data and an error)
emits a warning and returns the data received, and `df.attrs["partial"]` is True (it is always set,
False otherwise, also on ADX); pass `raise_on_partial=True` to raise `PartialResultError` instead
(Sentinel only). A time range
that starts before a table's Analytics retention (for example 120 days on a table that keeps 90):
the older rows are in long-term retention, which these queries cannot read.
Full reference: [docs/api.md](docs/api.md), or `help(exec_query)` in a notebook.

### ADX features on Sentinel data

Some KQL is documented only for Azure Data Explorer, for example `render anomalychart`. To use it
on Sentinel data, point `ADX_CLUSTER_URI` at the URL of one workspace and query with
`target="adx"`:

```sh
ADX_CLUSTER_URI=https://adx.monitor.azure.com$(az monitor log-analytics workspace show -g <rg> -n <name> --query id -o tsv)
# https://adx.monitor.azure.com/subscriptions/<GUID>/resourcegroups/<group>/providers/microsoft.operationalinsights/workspaces/<name>
```

```python
df = exec_query(
    "SigninLogs | where TimeGenerated > ago(7d) | make-series n=count() on TimeGenerated step 1h"
    " | extend (a, s, b) = series_decompose_anomalies(n)"
    " | render anomalychart with (anomalycolumns=a)",
    target="adx",
)
```

- `https://ade.loganalytics.io` works in place of `https://adx.monitor.azure.com`. The path is
  matched case-insensitively and one trailing `/` is dropped.
- `ADX_DATABASE` is not needed: the database is the workspace name from the URL. If it is set, it
  must name that workspace (case-insensitive), otherwise `ConfigurationError`. Unset a leftover
  value from a real cluster. The `SENTINEL_*` variables are not used on this route;
  `AZURE_TENANT_ID` applies as usual.
- Every query passes the same [cost guard](#cost-guard) as `target="sentinel"` (Analytics-plan
  tables only), with the same ARM permissions (`tables/read` and `savedSearches/read`, for
  example Log Analytics Reader), and nothing is sent if the plans cannot be read. The usual ADX
  rejections and `request_readonly` apply on top.
- `timespan` is still rejected, so filter on time in the KQL. There is no 1-day default, and the
  partial-result and retention-warning behaviour of `target="sentinel"` does not apply.
- A `.show` command may be plain words only (no pipe, second statement or new line). Microsoft
  documents only `.show functions`, `.show function <name>` and `.show database <name> schema as
  json` on the proxy, so others such as `.show tables` may be refused by the service.
- Rejected: a proxy host without a workspace path, a whole subscription or resource group, other
  proxy hosts (`ade.applicationinsights.io`, `adx.loganalytics.azure.com` ...), the sovereign-cloud
  proxies (`adx.monitor.azure.us`, `.cn`) and the Sentinel data lake.

### Time range (Sentinel)

The time range works like the portal's time picker.

| KQL has a time filter | `timespan` given | Result |
| --- | --- | --- |
| Yes | No | No API time range is sent ("set in query") |
| No | No | Last 1 day |
| No | Yes | `timespan` is used |
| Yes | Yes | Both apply (the narrower range wins) and a warning is logged |

`timespan` is a `timedelta`, a `(start, end)` tuple of datetimes, or a `(start, timedelta)`
tuple. Passing it with `target="adx"` raises an error.

Detection is a text heuristic: a time filter it can't see (for example inside a stored function
or saved query) isn't detected, so the 1-day default is applied on top. Pass `timespan`
explicitly in that case. The exact rules are in [docs/api.md](docs/api.md).

### Long periods (batch)

`exec_batch_query` runs the same KQL once per time window (default 1 day) and
returns the results concatenated in one DataFrame. `start` is a datetime, or a `timedelta` meaning
"that long before `end`"; `end` defaults to now (UTC; naive datetimes are taken as UTC).

```python
from datetime import timedelta
from security_notebook_tools import exec_batch_query

df = exec_batch_query(
    "SigninLogs | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
    " | summarize n = count() by UserPrincipalName",
    timedelta(days=30),
    merge_on="UserPrincipalName",  # group the per-day results by user ...
    agg_column="n",  # ... and sum the daily counts: one row per user
)
```

Each window's bounds are available to the query as `BatchStart` and `BatchEnd`; filter with
`x >= BatchStart and x < BatchEnd` in a `where` (half-open, so boundary rows aren't counted twice). This is
checked on both targets before any query is sent; other comparisons of the two names (`>`, `<=`,
`==`, `between` ...) are rejected. On Sentinel each window is also sent as the API time range. The
cost guard applies to every window: as the windows differ only in their bounds, it checks the
query and reads the table plans once per batch, not once per window, until those plans are 5
minutes old (the next window then checks again). The first failing window
stops the batch. See
[docs/api.md](docs/api.md).

Aggregations (`summarize`, `count`, `dcount` ...) run per window and are not combined unless you
pass `merge_on` (columns to group by) and `agg_column` (columns to aggregate), with `agg_func`
(default `"sum"`; any pandas aggregation name or a callable). Null keys are kept as a group. For
per-window `summarize` output use only functions that re-combine: `sum` of counts or sums, `min` of
mins, `max` of maxes. A mean of means, or a sum of `dcount`, is wrong; `summarize` the sum and the
count per window, re-aggregate both with `sum` and divide. To do the same on DataFrames you
already have, without querying, use [`merge_dataframe`](#merge).

Windows run one after another by default. `max_workers` (1 to 5) runs them in parallel: the first
window runs alone to check the query and warm the caches, then the rest run concurrently, with
results still in window order. 5 is the Log Analytics limit of concurrent queries per user (more
only queue on the server and eat into `timeout`); ADX's limit is shared with everyone on the
cluster, so raise it with care. A window that fails transiently (HTTP 429, 502/503, or a dropped connection such as "connection
reset by peer") is retried up to 4 times with
exponential backoff and jitter; any other failure stops the batch (running windows finish, the
rest are skipped). A connection reset that comes after the window ran for half of `timeout` or
more is a query cut off for being too slow, not a network blip: it is not retried, and the error
suggests a smaller `interval` or a larger `timeout`.

```python
df = exec_batch_query(kql, timedelta(days=30), max_workers=3)
```

Some windows can be too heavy for the server timeout (typically over data older than about 30
days). Pass `min_interval` to split a window that times out (HTTP 504 on either target, no
answer within `timeout` plus 30 seconds on Sentinel, or a connection reset after it ran for half
of `timeout`) into two
halves, again and again, until a half would be shorter than `min_interval`; then the batch fails
and the error names the smallest window tried. The result is the same as without splitting. It
must be positive and not longer than `interval`; by default a timed-out window fails the batch. A re-run (with `cache=True`) splits a window that
timed out before at once, instead of waiting for another timeout; `clear_cache()` or
`cache=False` tries it whole again.

```python
df = exec_batch_query(
    kql, timedelta(days=90), interval=timedelta(days=5), min_interval=timedelta(hours=1)
)
```

### Caching

Results are cached in memory by default (up to 32 distinct queries, least recently used dropped
first), so repeating a query in a notebook sends no query and costs nothing. A relative range
(a `timedelta`, including the default last 1 day) is not re-evaluated on a hit, so you get the
data from when the query first ran. Failures and partial results are not cached, and each call
gets its own copy (nested `dynamic` dicts and lists included), so changing a returned frame never
alters a later cached result. The cache is keyed on tenant, workspace and query, not on the
signed-in `az` account: after `az login` as a different account, or a change to your permissions,
call `clear_cache()`. `exec_batch_query` caches each window separately, so a re-run after a
failure or an interrupt reuses the windows that already succeeded and runs only the rest: all of
them for the same absolute `start` and `end`, and for a range relative to now (`start` a
`timedelta`, no `end`) every window but the first and last, because those windows are cut on a
fixed `interval` grid (midnight UTC for the default 1 day). Batch windows do not count against
the 32: every window of the 4 most recently run batch queries is kept, however many there are.

ADX queries also use the service's results cache and a higher row limit; see
[docs/api.md](docs/api.md#caching).

```python
df = exec_query("SigninLogs | take 100", cache=False)  # one fresh call

from security_notebook_tools import clear_cache

clear_cache()  # drop cached results, clients, credentials and table plans
```

Large results stay in memory until evicted or cleared. Details: [docs/api.md](docs/api.md).

### Timeout

`timeout` is the server-side timeout in seconds for both targets. Default 300; must be positive.

```python
df = exec_query("SigninLogs | summarize count() by UserPrincipalName", timeout=600)
```

### Query profile

`profile=True` returns the DataFrame as usual and shows a "Query profile" summary: wall time, the
service's execution time, CPU, memory, data scanned, cache, network and result size, with a share
bar where a ratio applies. Other statistics are in a collapsible list. The query always runs,
skipping the local result cache and, for Sentinel, the Log Analytics response cache. The statistics are not written to `notebooks.log`. They are also on the frame
as `df.attrs["profile"]`, a flat dict.

`exec_batch_query(..., profile=True)` runs every window fresh and shows the same summary for the
batch, plus a table with one row per window; in a notebook with the `charts` extra installed, a
chart of execution and CPU time per window follows the table. Its `df.attrs["profile"]` is a list
with one dict per window.

```python
df = exec_query("SigninLogs | take 100", profile=True)
```

To compare the statistics of two or more profiled results side by side, with each query's change
from the best one in every row (red when worse, a clear winner in green) and a short analysis of
the best query per category and overall, use `compare_performance`:

```python
from security_notebook_tools import compare_performance

compare_performance(df, other_df)
```

For a reliable measurement, run each query several times with `exec_query_runs` (one after another,
profiled, 1 to 100 runs after 2 discarded warm-up runs, `warmup=`). A partial run raises
`PartialResultError`, since it would skew the timings and Log Analytics blocks a query for several
minutes after it fails too often (`raise_on_partial=False` keeps partial runs). `compare_performance` takes the median of each list and shows the spread, and colours a change
only when the run range does not overlap the best query's; `labels=` names the columns:

```python
from security_notebook_tools import compare_performance, exec_query_runs

a = exec_query_runs("SigninLogs | take 100", 5)
b = exec_query_runs("SigninLogs | where ResultType == 0 | take 100", 5)
compare_performance(a, b, labels=["all", "success"])
```

### Display

Once the package is imported in a notebook, `display(df)` (or `df` as the last expression of a
cell) shows the row count above the table, for every DataFrame. `format_dataframe` and
`format_dataframe_by` show it as a caption above each table.

`format_dataframe(df)` returns a styled table for a notebook cell. Values are shown the way
Kusto returns them (by KQL type), nulls are blank, and it shows at most 1000 rows unless you
pass `max_rows=None`. Numbers have their digits grouped with spaces (`1 000 000 000.00000`).

```python
df = exec_query("SigninLogs | take 100")
format_dataframe(df)  # last expression in the cell renders the table
format_dataframe(df, max_rows=None)  # every row
```

Column headers, index labels and index names are HTML-escaped like cell values, so a value
that became a header through `pivot_dataframe` cannot run script in the notebook output.

`format_dataframe_by(df, key)` splits a result into one table per distinct value of `key`, in one
cell output. Each value becomes a heading above a table of its rows, without the `key` column:

```python
format_dataframe_by(df, "ResultType")
format_dataframe_by(df, "ResultType", columns=["UserPrincipalName", "AppDisplayName"])
```

The full rules are in [docs/api.md](docs/api.md).

### Charts

A query that ends in `| render <charttype> [with (...)]` keeps its chart spec in
`df.attrs["visualization"]` (a dict; absent when there is no `render`), and `render_dataframe(df)`
draws it with [Plotly](https://plotly.com/python/). Install the optional extra first:
`pip install "security-notebook-tools[charts]"` (plus the `git+` source from [Install](#install)).

```python
from security_notebook_tools import exec_query, render_dataframe

df = exec_query("""
SigninLogs
| summarize Signins = count() by bin(TimeGenerated, 1h), ResultType
| render timechart with (title="Sign-ins per hour")
""")
df.attrs["visualization"]  # {"visualization": "timechart", "title": "Sign-ins per hour"}
render_dataframe(df)  # a plotly Figure; last expression in the cell renders it
```

Supported: `timechart`, `linechart`, `areachart`, `stackedareachart`, `columnchart`, `barchart`
(`kind` default, unstacked, stacked or stacked100), `piechart`, `scatterchart`, `anomalychart`,
`card` and `table`, with the properties `title`, `xtitle`, `ytitle`, `xcolumn`, `ycolumns`,
`series`, `anomalycolumns`, `kind`, `legend=hidden`, `ymin`/`ymax`, `xaxis`/`yaxis` (`log`) and
`accumulate`. Other types (`pivotchart`, `ladderchart`, `timepivot`, `3Dchart`, `treemap`,
`sankey`, `plotly` ...) raise `ConfigurationError`, as does a chart with more than 100 traces
(reduce the series with `top` or `where`). A `make-series` result is expanded from its arrays; figure JSON in the data is never interpreted.
Text from the data (category values, column names, titles) is HTML-escaped before Plotly sees it,
so markup in telemetry is shown as text. A batch result (`exec_batch_query`) keeps the spec when
every window agrees on it.

To set the chart's title from Python, replacing any `title` in the render, pass
`render_dataframe(df, title="Sign-ins per hour")`.

To start a legend entry switched off, name it in `hidden`, exactly as the legend shows it:
`render_dataframe(df, hidden="fail")` or `hidden=["fail", "ok"]`. It stays in the legend, and
clicking it draws it. A name the legend does not have warns and is otherwise ignored.

Charts use a dark theme with the Dracula colours, with the legend underneath. If you set
`plotly.io.templates.default` yourself, your template is used instead;
`fig.update_layout(template="plotly")` makes one chart light, and `fig.update_layout(legend=...)`
moves the legend.

### Pivot

`pivot_dataframe(df, index, columns)` counts rows per combination (for example sign-ins per user
and `ResultType`); add `values` and `agg_func` to aggregate a column instead. The result is a flat
DataFrame that goes straight into `format_dataframe`. Null keys are kept as their own row or
column (`(null)`), `totals=True` adds a `Total` row and column (which `format_dataframe` shows in
bold, set off from the rest), and `max_columns` (default 100) stops a high-cardinality `columns`
key from building a huge table.

```python
df = exec_query("SigninLogs | project UserPrincipalName, ResultType, Duration")
format_dataframe(pivot_dataframe(df, "UserPrincipalName", "ResultType"))
format_dataframe(
    pivot_dataframe(df, "UserPrincipalName", "ResultType", "Duration", agg_func="mean", totals=True)
)
```

The full rules are in [docs/api.md](docs/api.md).

### Merge

`merge_dataframe(df, merge_on, agg_column)` groups rows by `merge_on` and aggregates `agg_column`
with `agg_func` (default `"sum"`), the same step `exec_batch_query` applies to its windows, on data
you already have. `df` is one DataFrame or a list of them (concatenated in order, as batch windows
are), so you can combine `exec_query` results over different periods or workspaces. No query is
run. The result has one row per key, sorted by the keys, with only the `merge_on` and
`agg_column` columns. Null keys are kept as a group, and the same caveat applies as for batches:
re-combine aggregates only with functions that compose (`sum`, `min`, `max`).

```python
from datetime import datetime
from security_notebook_tools import exec_query, merge_dataframe

kql = "SigninLogs | summarize n = count() by UserPrincipalName"
jan = exec_query(kql, timespan=(datetime(2026, 1, 1), datetime(2026, 2, 1)))
mar = exec_query(kql, timespan=(datetime(2026, 3, 1), datetime(2026, 4, 1)))
merge_dataframe([jan, mar], "UserPrincipalName", "n")  # one row per user
```

The full rules are in [docs/api.md](docs/api.md).

## Logging

The `security_notebook_tools` logger does not propagate to the root logger, so a
`logging.basicConfig` call or a root handler does not receive the package's records (see below).

Every log record at INFO and above from the `security_notebook_tools` logger and its children
(`auth`, `config`, `sentinel`, `adx`, `timerange`, `tablepolicy`, `query`, `batch`, `format`,
`pivot`, `merge`) is appended to `notebooks.log` in your project root (the nearest
directory above the working directory with `.git` or `pyproject.toml`, never looking above your
home directory, else the working directory). The file is created with permissions 0600 and is not written if it
is a symbolic link, a hard link or owned by someone else; an existing file with group or other
permission bits is set to 0600 when opened. WARNING and above from the `azure` SDK
loggers go there too, so Azure SDK warnings now appear only in `notebooks.log`, not in the cell's
stderr. Nothing is printed to the notebook cell unless you pass `debug=True` (see
[Debug output](#debug-output-in-the-cell)). Add `notebooks.log` to your `.gitignore`.

Each line names the notebook that wrote it (its file name, in brackets after the logger), so
several notebooks can share one log file. VS Code and Jupyter Server 2.0+ both report it; when
the name is unknown, such as in a plain script, the bracket is left out (see
[docs/api.md](docs/api.md#logging) for details).

```text
2026-10-23T14:02:11.402Z INFO security_notebook_tools.query [hunt.ipynb]: exec_query: started target=sentinel timeout=300 cache=True kql=hmac:1a2b3c4d5e6f len=24
2026-10-23T14:02:12.101Z INFO security_notebook_tools.sentinel [hunt.ipynb]: Log Analytics query: done in 0.84s workspace=1111… kql=hmac:1a2b3c4d5e6f len=24 timespan=1 day, 0:00:00 server_timeout=300 status=Success
2026-10-23T14:02:12.247Z INFO security_notebook_tools.query [hunt.ipynb]: exec_query: finished in 1.01s tables=1 rows=10 columns=4
```

Levels are the same everywhere: DEBUG is internal detail and never reaches the file; INFO is an
operation starting or completing (including each dependency call with its duration, cache hits,
misses and bypasses); WARNING is something recoverable or refused (a failed dependency call, a
retry, partial results, a call rejected by validation or the cost guard); ERROR is an operation
that failed with an exception reaching you, logged once per failed call.

The file never contains sensitive data. KQL text is logged only as a fingerprint
(`kql=hmac:<12 hex> len=<n>`, keyed with a random per-process key); result values, environment
variable values, HTTP headers and bodies, tokens, credentials and `timespan` values (only a
duration or dates) are never logged, and workspace, host and database names are masked. SDK
error messages are best effort: shortened, with quoted text, known secret shapes and
identifiers removed. Whatever is logged is also redacted by
the file formatter: tokens, `Authorization` values, URL query strings, `sig=`/`code=`/`token=`/
`key=`/`password=` style parameters, email addresses, IP addresses, GUIDs (first four digits
kept) and user names in home directories. Control characters (ESC and other C0/C1 controls, DEL)
and bidirectional override characters are written as visible escapes such as `\x1b` and
`\u202e` (tab is kept), so telemetry cannot hide text in the file or drive a terminal that
displays it. Tracebacks list files and lines but no source text.

DEBUG records carry raw KQL, identifiers and tracebacks, which is why the logger does not
propagate to the root logger: a `logging.basicConfig` handler or a log shipper on the root would
otherwise receive them unredacted even without `debug=True`. To capture the package's records,
attach a handler to the `security_notebook_tools` logger. It sees every record, DEBUG included,
unredacted, and where it sends them is your responsibility. Setting
`logging.getLogger("security_notebook_tools").propagate = True` restores the old routing, with the
same caveat. `notebooks.log` is unchanged.

### Debug output in the cell

To see what a call does, pass `debug=True` to `exec_query`, `exec_query_file`, `exec_query_runs`, `exec_batch_query`,
`format_dataframe`, `format_dataframe_by`, `pivot_dataframe`, `merge_dataframe` or
`compare_performance`. While that call
runs, the package's log records at DEBUG and above are also printed to the cell's output, in the
same line format as the file but unredacted (KQL text, workspace IDs and cluster URIs are shown in full):

```python
df = exec_query("SigninLogs | take 100", debug=True)
```

```text
2026-10-23T14:02:11.402Z INFO security_notebook_tools.query: exec_query: started target=sentinel timeout=300 cache=True kql=hmac:1a2b3c4d5e6f len=24
2026-10-23T14:02:11.403Z DEBUG security_notebook_tools.config: SENTINEL_WORKSPACE_ID: read from the environment
2026-10-23T14:02:11.404Z INFO security_notebook_tools.query: Result cache miss; running the query on Sentinel
2026-10-23T14:02:12.247Z INFO security_notebook_tools.query: exec_query: finished in 0.85s tables=1 rows=10 columns=4
```

It covers the call and everything it calls: `exec_batch_query(..., debug=True)` covers every
window, also with `max_workers`. Other calls print nothing, including ones running at the same time, and so does
everything after the call returns or raises. It is off by default, only the package's own
records are shown (not the Azure SDK loggers'), and DEBUG records are never written to
`notebooks.log`. The cell shows the raw text, which is not written to the file; be careful when sharing a
notebook saved with debug output, because notebooks are saved with their outputs.

## Security

- **Authentication** is only via the Azure CLI (`az login`). The package stores no secrets;
  tokens are cached by the Azure CLI and `azure-identity` in memory.
- **ADX is read-only.** Only `.show` management commands are accepted (anything else raises
  `ConfigurationError` before any request), and every ADX request is sent with the
  server-enforced `request_readonly` option, which callers cannot turn off.
- **Sentinel** queries use the Log Analytics query API, which is read-only, and pass the cost
  guard described below.
- **ADX cannot reach the Sentinel data lake, and reaches Log Analytics only through the cost
  guard.** The cluster URI host must be a Kusto cluster domain (`*.kusto.windows.net`,
  `*.kusto.fabric.microsoft.com`,
  `*.kusto.azuresynapse.net`, the US government, China and other sovereign-cloud Kusto domains;
  the list is taken from `azure-kusto-data`'s trusted endpoints). The Sentinel data lake
  (`*.securityplatform.microsoft.com`) and the Log Analytics / Application Insights / Azure
  Monitor ADX proxy (`ade.loganalytics.io`, `ade.applicationinsights.io`, `adx.*`) are rejected,
  with one exception: the URL of a single workspace on `adx.monitor.azure.com` or
  `ade.loganalytics.io` (see [ADX features on Sentinel data](#adx-features-on-sentinel-data)).
  Every query on it passes the cost guard, which reads plans from `management.azure.com`, so
  sovereign-cloud proxies and URLs for a whole subscription or resource group stay rejected.
  ADX queries and `.show` commands using `cluster()`, `external_table()`, `externaldata`, calls
  through escaped names (`['cluster'](...)`) or data-reading `evaluate` plugins (`sql_request`,
  `http_request`, `python`, `r`, `ai_*` ...) are rejected before any request is made, as is ADX
  text that cannot be tokenized with certainty (an unterminated string, control characters, or
  non-ASCII characters outside strings and comments). The client cannot see functions stored in
  the ADX database, so a stored function that calls `cluster()` is not caught: for that, add an
  ADX callout policy on the cluster that denies the data lake and proxy hosts.
- **Configuration is validated** on every call: workspace ID must be a GUID, workspace resource
  ID a strict `/subscriptions/<GUID>/resourceGroups/<group>/providers/Microsoft.OperationalInsights/workspaces/<name>`
  ID, tenant ID a GUID or domain name, cluster URI a plain `https://<host>` URI (no user info, port other than 443,
  path, query or fragment; the one path allowed is that of a workspace URL), and the database name
  non-blank without control characters.
- **Logs are off by default.** When enabled, INFO logs include the first 200 characters of each
  KQL query, which may contain sensitive indicators. Treat log output accordingly.
- **Output is escaped.** `format_dataframe` and `format_dataframe_by` HTML-escape cell values,
  headings, column headers (all `MultiIndex` levels), index labels and index and column names, because telemetry can control
  them (for example a value that becomes a header through `pivot_dataframe`). `notebooks.log`
  shows control and bidirectional override characters as escapes, and is set to 0600.
- **Partial results are marked.** Every frame has `df.attrs["partial"]`, and batch frames have
  `attrs["partial_windows"]`; `merge_dataframe` and `pivot_dataframe` carry them on. Check them
  before relying on counts, or use `raise_on_partial=True`.
- **`.env` is trusted input.** VS Code loads it into the kernel (`python.envFile`). It sets
  `ADX_CLUSTER_URI`, and can also set `HTTPS_PROXY`, `REQUESTS_CA_BUNDLE` / `SSL_CERT_FILE` and
  `PATH` (which `az` runs from). The cluster check only requires a Microsoft Kusto domain (such as
  `*.kusto.windows.net`), so any cluster on those domains, including one in another tenant, is
  accepted and would receive the query and a Kusto access token. Review `.env`, check the cluster
  host, and never use a `.env` from an untrusted source.
- **Notebook outputs are data.** An `.ipynb` stores query results, rendered tables, `debug=True`
  output and error tracebacks, and errors can include raw service messages (UPNs, resource IDs,
  query fragments). Strip outputs (for example with `nbstripout` or "Clear All Outputs") before
  committing or sharing a notebook, and avoid `%xmode Verbose` with these calls.
- **The result cache ignores who is signed in.** It is keyed on tenant, workspace and query, not
  on the `az` account. After `az login` as a different account or a permission change, call
  `clear_cache()`.
- **Supply chain.** Install pinned to a full commit SHA rather than a tag (tags can be moved,
  and an unpinned install takes whatever `main` is), and install with `uv sync --locked`;
  `uv.lock` records hashes.

### Cost guard

Basic, Auxiliary and Sentinel data lake tables bill per GB scanned, and the Log Analytics query
API cannot refuse them. So `exec_query` only reads tables on the **Analytics** plan (Defender
XDR tables streamed into the workspace count when they are on the Analytics plan), and checks
this client-side before every Sentinel query is sent.

How it works:

- It reads the workspace, its tables (with their plan) and its saved functions from Azure
  Resource Manager (the workspace named by `SENTINEL_SUBSCRIPTION_ID`, `SENTINEL_RESOURCE_GROUP`
  and `SENTINEL_WORKSPACE_NAME`), using the Azure CLI credential. Needs
  `Microsoft.OperationalInsights/workspaces/tables/read` and `.../savedSearches/read` (for
  example Log Analytics Reader on the workspace). The workspace's `customerId` must equal
  `SENTINEL_WORKSPACE_ID`, otherwise the query is refused.
- The result is cached for 5 minutes (plans can change), per workspace and tenant.
- **It fails closed.** If the plans cannot be read (no network, no access, unexpected response)
  the query is not sent and a `QueryError` says the tiers could not be verified.
- Any plan other than exactly `Analytics`, or a missing plan, counts as forbidden.

Allowed: Analytics tables (exact case); `let`-bound names; `join`, `lookup` and `union` of Analytics tables
(named explicitly); subqueries over them; `print`, `datatable`, `range`; the built-in KQL
scalar, aggregate and window functions (`ago`, `tostring`, `count`, `dcount`, `arg_max`,
`row_number`, the `array_*`, `bag_*`, `set_*`, `series_*`, `geo_*`, `ipv4_*`, `datetime_*`,
`parse_*`, `format_*`, `url_*` families, listed by exact name ...); functions you define with `let f = (...) { ... }`;
and ordinary `evaluate` plugins such as `bag_unpack`, `pivot` and `narrow`. Names that appear
only inside string literals or comments are ignored.

Rejected:

- Any table not on the Analytics plan, wherever its name appears in the query.
- **Any call to a function that is not a built-in KQL function or defined with `let` in the
  same query.** That includes saved functions and parsers, the built-in Sentinel parsers
  (`_Im_*`, `_ASim_*`, which are not listed as saved searches) and `_GetWatchlist()`. A scalar
  function missing from the built-in list is rejected too (fail closed). The target of `invoke`
  must be a `let` function, and a lone name passed to one must be `let`-bound or an Analytics
  table.
- **Any operator after a pipe that is not on the list of tabular operators**, which is:
  `where`/`filter`, `project`, `project-away`, `project-keep`, `project-rename`,
  `project-reorder`, `extend`, `summarize`, `count`, `take`/`limit`, `top`, `top-nested`,
  `top-hitters`, `sort`/`order`, `distinct`, `join`, `lookup`, `union`, `mv-expand`, `mv-apply`,
  `parse`, `parse-where`, `parse-kv`, `evaluate`, `render`, `sample`, `sample-distinct`,
  `serialize`, `as`, `getschema`, `invoke`, `make-series`, `make-graph`, `graph-match`,
  `graph-to-table`, `graph-shortest-paths`, `graph-mark-components`, `partition`, `fork`,
  `facet`, `scan`, `reduce`, `consume`. Multi-word operators such as `project-away` count as
  one. Everything else is rejected, for example `graph-merge`, `macro-expand`, `search` and
  `find`. Operators with a tabular operand have it checked as a source: `join`, `lookup`,
  `union`, `invoke`, `evaluate`, `make-graph` (every `with` table), `fork`, `facet`,
  `partition`, `mv-apply`.
- Unknown names. Every tabular source must be a `let`-bound name or an Analytics table: the
  start of each statement, the value of `let`, `union`/`join`/`lookup` operands, subqueries,
  `materialize()`/`toscalar()`/`view()` arguments, the sub-queries of `partition`, `fork`,
  `facet` and `mv-apply`, the `with` tables of `make-graph`, and a lone name at the start of an
  argument to a `let` function (`f(t=Name)`), and every element that starts with a name in an
  `in`, `!in`, `in~`, `!in~`, `has_any` or `has_all` list (so `x in (colA, "b")` needs `colA`
  to be `let`-bound). A `let` name is visible only inside the brackets it was defined in, and
  only the `| as name` operator binds a name.
- `let` functions (a lambda, a `view`, or an alias of one) named like a KQL keyword or operator,
  or any part of a hyphenated operator (`take`, `project`, `keep`, `kv` ...), and calls to a
  name bound by `let`, a parameter or `as` that is not a `let` function, even a built-in name.
  A spaced `project - keep(...)` is `project` followed by a call, not `project-keep`.
- **Case.** Keywords and function names are case-sensitive, like the service (`Print` and
  `Union` are plain names). Table names must match the case of the workspace's table exactly:
  `signinlogs` is rejected with a hint to use `SigninLogs`, because a different spelling might
  not be that table. Rejection of non-Analytics tables and saved functions stays
  case-insensitive.
- `search`, `find`, `union *` or any `union` wildcard, `table()`, `workspace()`, `app()`,
  `resource()`, `adx()`, `arg()` in any form other than the one allowed below, `cluster()`, `database()`, `external_table()`, `externaldata`,
  calls through escaped names (`['table']('x')`), and the `evaluate` plugins `sql_request`,
  `cosmosdb_sql_request`, `http_request`, `http_request_post`, `mysql_request`,
  `postgresql_request`, `azure_digital_twins_query_request`, `infer_storage_schema`,
  `ai_embeddings`, `ai_chat_completion`, `ai_chat_completion_prompt`, `python`, `r`, and any
  plugin not known to read only its input.
- KQL it cannot analyse with certainty: unterminated strings, control characters or line
  separators anywhere, non-ASCII characters outside strings and comments, a name glued to a
  number (`10AuxT`), unbalanced brackets, an empty query or one with only definitions.

**Azure Resource Graph.** `arg("").<table>` (for example `arg("").Resources`) is allowed as a
table source anywhere a source is allowed, because Azure Resource Graph is free and
cross-service queries are read-only. Only an empty plain string (`""` or `''`) and these tables
(matched case-insensitively) are accepted: Resources, ResourceContainers, SecurityResources,
AdvisorResources, AlertsManagementResources, AuthorizationResources, ComputeResources,
HealthResources, PolicyResources, ResourceChanges, ResourceContainerChanges,
ServiceHealthResources, TagResources, AppServiceResources, NetworkResources,
KubernetesConfigurationResources, ExtendedLocationResources, GuestConfigurationResources,
MaintenanceResources, PatchAssessmentResources, PatchInstallationResources,
DesktopVirtualizationResources, IoTSecurityResources, InsightsResources,
RecoveryServicesResources. Anything else (`arg("sub")`, `arg()`, `arg(@"")`, a bare `arg("")`
without `.<table>`, `['arg']("")`, an unknown table) is rejected with the list of tables.
Whitespace and comments between the tokens are ignored. This is a Preview feature of Azure
Monitor: results are capped at 1,000 rows, and a `join` with a Log Analytics table needs
`hint.remote=left` or `hint.remote=right` (a `union` needs no hint). If a workspace table has
the same name as an ARG table and is not on the Analytics plan, the query is rejected.

Limits: the check is a conservative text analysis (a tokenizer, not a full KQL parser), so it
is a guard and not a guarantee.

- It can reject harmless KQL: a column or variable named like a non-Analytics table or a saved
  function, a column named `search`, `find`, `join`, `lookup` or `union`, `x in (SomeColumn)`,
  a column passed to a `let` function, a scalar function that is not in the built-in list, a
  tabular operator that is not on the list, a table name in the wrong case, and ASIM parsers
  and `_GetWatchlist()` by design.
- It can miss things it does not know about: a table that is not in the cached policy because
  it was created or moved to another plan within the 5-minute cache; a name used only as a
  lone argument of an ordinary built-in call (rule (b) still catches every known non-Analytics
  table and saved function by name), or in a position of a listed operator that it models
  imperfectly (graph patterns are skipped, for example);
  differences between its tokenizer and the service's lexer in rare literal forms.
- It cannot see inside functions stored in the workspace other than by alias, which it rejects.

For a server-enforced guarantee, run with an identity that has table-level RBAC limited to the
Analytics tables and no Sentinel data lake roles, and set Azure budget alerts on the Basic,
Auxiliary and Sentinel data lake meters.

## Errors

The exception classes are not part of the public API; read the message. Messages you may see:

- `No workspace_id configured: set the $SENTINEL_WORKSPACE_ID environment variable.` (similarly for
  `cluster_uri` / `$ADX_CLUSTER_URI` and `database` / `$ADX_DATABASE`): set the env var.
- `No ... configured: set the $SENTINEL_RESOURCE_GROUP environment variable.` (similarly
  `$SENTINEL_SUBSCRIPTION_ID` and `$SENTINEL_WORKSPACE_NAME`): the cost guard needs all three to
  locate the workspace.
- `Invalid $SENTINEL_WORKSPACE_ID: ...` (similarly `$SENTINEL_SUBSCRIPTION_ID`,
  `$SENTINEL_RESOURCE_GROUP`, `$SENTINEL_WORKSPACE_NAME`, `$AZURE_TENANT_ID`, `$ADX_CLUSTER_URI`,
  `$ADX_DATABASE`): the value failed validation; see Security. An `$ADX_CLUSTER_URI` that is
  not a Kusto cluster domain (the Sentinel data lake and any Log Analytics proxy URL that is not
  a single-workspace URL included) says so and shows the workspace form. An `$ADX_DATABASE` that
  does not name the workspace in a workspace URL is reported the same way.
- `$SENTINEL_WORKSPACE_ID (...) does not match the workspace behind $SENTINEL_SUBSCRIPTION_ID /
  $SENTINEL_RESOURCE_GROUP / $SENTINEL_WORKSPACE_NAME (customerId ...)`: the ID and the three
  name variables point at different workspaces.
- `Could not verify Sentinel table tiers (...), so the query was not sent.`: the cost guard
  could not read table plans from Azure Resource Manager; check `az login` and the
  `tables/read` and `savedSearches/read` permissions. Nothing was sent.
- `Cost guard: table 'X' is on the Basic plan; only Analytics-plan tables can be queried ...`,
  `Cost guard: X() is not a built-in KQL function or a function defined with `let` ...`,
  `Cost guard: 'X' is a saved function or parser ...`, `Cost guard: 'X' is not a let-bound name
  or a known Analytics-plan table ...`, `Cost guard: `search` is not allowed ...`, and similar:
  the query was rejected and not sent; see Cost guard.
- `` `cluster()` is not allowed with target='adx' ... ``: an ADX query or command used a
  construct that could reach the data lake or a workspace.
- `Only '.show' management commands are allowed; ADX access is read-only.`
- `timespan only applies to Sentinel; filter on time in the KQL for ADX.`
- `timeout must be a positive number of seconds, got ...`
- `Unknown target ...; use 'sentinel' or 'adx'.`
- `Sentinel query failed: ...` / `ADX query failed: ...` / `ADX command failed: ...`: the
  service rejected the query (bad KQL, no access, timeout); the service's message follows,
  with a hint for the HTTP status and the service error code. A Sentinel request is also
  abandoned when it has not been answered within `timeout` plus 30 seconds in total (the message
  says so). `... could not reach the service:
  [Errno 104] connection reset by peer ...` (or refused, timed out, DNS) is a dropped
  connection; `exec_batch_query` retries it.
- `... no Azure credential available ...`: install the Azure CLI and run `az login`.
- `Unexpected X during ...`: an error the package does not handle yet. It is logged at ERROR
  with its traceback to `notebooks.log` in the project root, and the original exception is
  chained. Please report it.
- `Sentinel query returned partial results: ...`: a warning, not an error, unless you pass
  `raise_on_partial=True` (the default for `exec_query_runs`), which raises `PartialResultError` (`partial_error` is the service
  error, `partial_data` the DataFrames received, `visualization` the raw render spec). `exec_batch_query` instead warns once,
  `Batch query returned partial results for N of M windows ...`, and raises (naming the window)
  with `raise_on_partial=True`.
- `<Table> keeps N days in Analytics ...`: a warning, not an error. The time range reaches back
  past the table's Analytics retention, so the older part returns no rows.

The configuration errors above are also `ValueError`s.

## Development

Python 3.14 (see `.python-version`). With Nix (flakes), `nix develop` provides Python, uv and
ruff and activates `.venv`; with direnv, `direnv allow` (uses `.envrc`). Flakes only see
git-tracked files, so `git add` new files first. Without Nix, use plain uv:

```sh
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv build
```

Docstrings use Google style, checked by ruff's `D` rules. Contributor and AI-agent notes are in
[CLAUDE.md](CLAUDE.md); release notes in [CHANGELOG.md](CHANGELOG.md).

## Documentation

- [docs/api.md](docs/api.md): API reference.
- [docs/notebook-setup.md](docs/notebook-setup.md): Jupyter and VS Code setup.

## License

MIT. See [LICENSE](LICENSE).
