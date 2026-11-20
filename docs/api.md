# API reference

The public API is exactly these names, importable from `security_notebook_tools`:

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
    render_dataframe,
    clear_cache,
)
import security_notebook_tools

security_notebook_tools.__version__  # "12.1.0"
```

Submodules are private and may change. The exception classes are not exported.

## exec_query

```python
exec_query(
    kql: str,
    timespan: Timespan | None = None,
    *,
    target: Literal["sentinel", "adx"] = "sentinel",
    timeout: int = 300,
    cache: bool = True,
    raise_on_partial: bool = False,
    debug: bool = False,
    profile: bool = False,
) -> pandas.DataFrame
```

Run KQL against Microsoft Sentinel (default) or Azure Data Explorer (ADX). Authentication uses
the Azure CLI, so run `az login` first. Sentinel queries pass the [cost guard](#cost-guard-sentinel-only).

`Timespan` is `timedelta | tuple[datetime, datetime] | tuple[datetime, timedelta]`.

### Parameters

| Name | Description |
| --- | --- |
| `kql` | The KQL query, a non-blank string. With `target="adx"`, text starting with `.` (after leading whitespace) is run as a management command, but only `.show` commands (such as `.show tables`, case-insensitive) are allowed; any other command raises `ConfigurationError` without contacting the service. Every ADX request is sent read-only (`request_readonly`), and ADX text using `cluster()`, `external_table()`, `externaldata` or a data-reading `evaluate` plugin (`sql_request`, `http_request`, `python`, `r` ...) is rejected, as is text with an unterminated string, control characters or non-ASCII characters outside strings and comments. With `target="sentinel"` or a workspace URL it must pass the cost guard, and on a workspace URL a `.show` command may only be plain words (no pipe). |
| `timespan` | Sentinel only. A `timedelta` (the period ending now), a `(start, end)` tuple of datetimes, or a `(start, timedelta)` tuple (positive length; a naive datetime is taken to be UTC). Passing it with `target="adx"` raises `ConfigurationError`; filter on time in the KQL instead. |
| `target` | `"sentinel"` (default) or `"adx"`. |
| `timeout` | Server-side timeout in seconds (default 300); must be a positive `int`. Applies to both targets. |
| `cache` | If true (default), reuse a cached result for the same query and send nothing; if false, always run it and neither read nor write the cache. See [Caching](#caching). |
| `raise_on_partial` | Sentinel only; no effect with `target="adx"`. If true, a partial result (the service returned some data and an error) raises `PartialResultError` instead of being returned with a warning. Default false. |
| `debug` | If true, also print this call's log records, at DEBUG and above, to the notebook cell's output while it runs, including the calls it makes (clients, credentials, table policy, the query itself). Default false. The lines are printed unredacted (debug output is not written to the file; be careful when sharing a notebook saved with debug output). See [Debug output](#debug-output-in-the-cell). |
| `profile` | If true, return the DataFrame as usual and show a "Query profile" summary in the cell output (written to stderr outside IPython). Default false. See [Query profile](#query-profile). |

`target`, `timeout`, `cache`, `raise_on_partial`, `debug` and `profile` are keyword-only.

### Environment variables

Read on every call (not cached), so changing `os.environ` takes effect immediately.

| Variable | Used for | Required |
| --- | --- | --- |
| `SENTINEL_WORKSPACE_ID` | Sentinel workspace ID (a GUID) | `target="sentinel"` |
| `SENTINEL_SUBSCRIPTION_ID` | Subscription ID (a GUID) of the workspace (used by the cost guard) | `target="sentinel"` |
| `SENTINEL_RESOURCE_GROUP` | Resource group name of the workspace (used by the cost guard) | `target="sentinel"` |
| `SENTINEL_WORKSPACE_NAME` | Log Analytics workspace name (used by the cost guard) | `target="sentinel"` |
| `ADX_CLUSTER_URI` | ADX cluster URI (`https://<host>`), or the URL of one workspace (see below) | `target="adx"` |
| `ADX_DATABASE` | ADX database; not needed on a workspace URL | `target="adx"` on a cluster |
| `AZURE_TENANT_ID` | Tenant for the Azure CLI credential (GUID or domain name) | No (defaults to the CLI's current tenant) |

[notebook-setup.md](notebook-setup.md) shows Azure CLI commands that print every value.

An empty variable counts as unset. Values are validated on every call; an invalid one raises
`ConfigurationError` naming the variable:

- Workspace ID: a GUID in the 8-4-4-4-12 hex form.
- Subscription ID: a GUID in the 8-4-4-4-12 hex form.
- Resource group: 1-90 ASCII letters, digits and `_ - . ( )`, not ending in `.`.
- Workspace name: 4-63 ASCII letters, digits and `-`.
- The package assembles these three into the workspace's ARM resource ID. They must name the
  same workspace as `SENTINEL_WORKSPACE_ID` (checked against the workspace's `customerId`).
- Tenant ID: a GUID, or a DNS-style domain (dot-separated labels of letters, digits and `-`).
- Cluster URI: scheme exactly `https`, a DNS host name, no user info, no port other than 443,
  no query or fragment, and no path except on a workspace URL (a trailing `/` is dropped). The
  host must end in a Kusto
  cluster domain, taken from `azure-kusto-data`'s trusted endpoints: `.kusto.windows.net`,
  `.kustomfa.windows.net`, `.kusto.azuresynapse.net`, `.kusto.fabric.microsoft.com`,
  `.kusto.data.microsoft.com`, and the US government, China, and other sovereign-cloud Kusto
  domains. The Sentinel data lake (`*.securityplatform.microsoft.com`) and the Log Analytics /
  Application Insights / Azure Monitor ADX proxy (`ade.loganalytics.io`,
  `ade.applicationinsights.io`, `adx.*`) are therefore rejected: they bill per GB scanned.
- Workspace URL, the one exception: `https://adx.monitor.azure.com` or `https://ade.loganalytics.io`
  followed by the path of a single workspace,
  `https://adx.monitor.azure.com/subscriptions/<GUID>/resourcegroups/<group>/providers/microsoft.operationalinsights/workspaces/<name>`
  (path matched case-insensitively). It lets ADX-only KQL such as `render anomalychart` run on
  Sentinel data with `target="adx"`. Bare proxy hosts, URLs for a whole subscription or resource
  group, other proxy hosts and the sovereign-cloud proxies (`adx.monitor.azure.us`, `.cn`) are
  still rejected. On this route:
  - `ADX_DATABASE` is not needed; the database is the workspace name from the URL. If it is set,
    it must name that workspace (case-insensitive), otherwise `ConfigurationError`.
  - The `SENTINEL_*` variables are not used; `AZURE_TENANT_ID` applies as usual.
  - Every query passes the same cost guard as `target="sentinel"` (see below), needs the same ARM
    permissions (`tables/read`, `savedSearches/read`) and is not sent if the plans cannot be read.
  - A `.show` command may be plain words only (no pipe, second statement or new line), or
    `ConfigurationError` is raised before sending. The service documents only `.show functions`,
    `.show function <name>` and `.show database <name> schema as json` on the proxy.
  - `timespan` is still rejected, so filter on time in the KQL. There is no 1-day default, and
    the partial-result and retention-warning behaviour of `target="sentinel"` does not apply.
- Database: not blank and no control characters; otherwise any name.

Clients are created on first use and cached per
workspace/cluster and tenant.

### Cost guard (Sentinel only)

The same guard also checks every `target="adx"` query sent to a workspace URL.

Basic, Auxiliary and Sentinel data lake tables bill per GB scanned, and the Log Analytics query
API cannot refuse them, so a Sentinel query may only read tables on the **Analytics** plan
(Defender XDR tables streamed into the workspace count when they are on that plan). The check
runs client-side before the query is sent, in `exec_query` and in the Sentinel client:

1. The workspace, its tables (with their plan) and its saved functions are read from Azure
   Resource Manager for the workspace named by `SENTINEL_SUBSCRIPTION_ID`,
   `SENTINEL_RESOURCE_GROUP` and `SENTINEL_WORKSPACE_NAME`, using the Azure CLI credential
   (needs `Microsoft.OperationalInsights/workspaces/tables/read` and `.../savedSearches/read`,
   for example Log Analytics Reader). The workspace's `customerId` must equal
   `SENTINEL_WORKSPACE_ID`. The result is cached for 5 minutes per workspace and tenant.
   `exec_batch_query` does this, and the analysis below, once per batch rather than per window,
   until the table plans it used are 5 minutes old; the next window then checks again.
2. If that fails for any reason the query is not sent (`QueryError`: the tiers could not be
   verified). There is no fallback to "allow".
3. The KQL is tokenized (comments and string literals are ignored) and rejected if it contains:
   - `search`, `find`, `table()`, `workspace()`, `app()`, `resource()`, `adx()`, `arg()`,
     `cluster()`, `database()`, `external_table()`, `externaldata`, a call through an escaped
     name (`['table']('x')`), or the `evaluate` plugins `sql_request`, `cosmosdb_sql_request`,
     `http_request`, `http_request_post`, `mysql_request`, `postgresql_request`,
     `azure_digital_twins_query_request`, `infer_storage_schema`, `ai_embeddings`,
     `ai_chat_completion`, `ai_chat_completion_prompt`, `python`, `r`, or any plugin not known
     to read only its input;
   - `union` with a wildcard operand (`union *`, `union Sec*`);
   - any identifier, anywhere, equal to a table that is not on the Analytics plan (a missing
     plan counts as not Analytics) or to a saved function alias;
   - **an operator after a pipe that is not on the allowlist** of tabular operators:
     `where`/`filter`, `project`, `project-away`, `project-keep`, `project-rename`,
     `project-reorder`, `extend`, `summarize`, `count`, `take`/`limit`, `top`, `top-nested`,
     `top-hitters`, `sort`/`order`, `distinct`, `join`, `lookup`, `union`, `mv-expand`,
     `mv-apply`, `parse`, `parse-where`, `parse-kv`, `evaluate`, `render`, `sample`,
     `sample-distinct`, `serialize`, `as`, `getschema`, `invoke`, `make-series`, `make-graph`,
     `graph-match`, `graph-to-table`, `graph-shortest-paths`, `graph-mark-components`,
     `partition`, `fork`, `facet`, `scan`, `reduce`, `consume`. Hyphenated names are one
     operator. Others (`graph-merge`, `macro-expand`, ...) are rejected. The tabular operands of
     `join`, `lookup`, `union`, `invoke`, `evaluate`, `make-graph` (every `with` table), `fork`,
     `facet`, `partition` and `mv-apply` are checked as sources;
   - **a call `name(...)` where `name` is not a built-in KQL scalar, aggregate or window
     function and not a function defined with `let f = (...) { ... }` that is in scope.** This
     rejects saved functions and the built-in Sentinel parsers (`_Im_*`, `_ASim_*`, which are
     not saved searches) and `_GetWatchlist()`. The target of `invoke` must be a `let`
     function; a lone name passed to one must be `let`-bound or an Analytics table. A call to a
     name bound by `let`, a parameter or `as` is rejected unless that name is a `let` function,
     even if it is also a built-in name (`let min = 1; print min(2, 3)`);
   - a function defined with `let` (a `(...) { ... }` lambda, a `view`, or an alias of one)
     whose name is a KQL keyword or operator, or any part of a hyphenated operator (`take`,
     `project`, `keep`, `kv`, `away` ...). Scalar and tabular `let`s may use such names
     (`let limit = 10`);
   - a tabular source that is not a `let`-bound name or an Analytics table. Sources are the
     start of every statement (other than `let`, `set`, `declare`, `alias`, `pattern`,
     `restrict`), the value of `let x =`, `union`/`join`/`lookup` operands, the first name
     inside `(` or `{` when followed by `|`, `)` or `}` (subqueries, `materialize()`,
     `toscalar()`, `view()`, `x in (T)`), every element that starts with a name in an `in`,
     `!in`, `in~`, `!in~`, `has_any` or `has_all` list (so a column reference there, as in
     `x in (colA, "b")`, is rejected unless `let`-bound), sub-queries of `partition`, `fork`,
     `facet` and `mv-apply`, the `with` tables of `make-graph`, and a lone name at the start of
     an argument to a `let` function (`f(t=Name)`). A `let` name is visible after its statement
     and only inside the brackets it was defined in, parameters only inside their body, and only
     the `| as name` operator binds a name, visible within its statement. A hyphenated operator
     must be written without spaces (`project-keep`): `project - keep(...)` is `project`
     followed by a call. Keywords and function
     names are case-sensitive (`Print` is a name). Table names must match the workspace's
     spelling exactly (`signinlogs` is rejected with a hint to use `SigninLogs`);
   - text it cannot analyse with certainty (unterminated strings, control characters or line
     separators anywhere, non-ASCII characters outside strings and comments, a name glued to a
     number such as `10AuxT`, unbalanced brackets, no query body).

   `print`, `datatable`, `range`, `materialize`, `toscalar` and ordinary `evaluate` plugins
   such as `bag_unpack` are allowed.

**Azure Resource Graph.** `arg("").<table>` is allowed as a table source everywhere a source is
checked (statement start, `let` values, `union`/`join`/`lookup` operands, sub-queries, `let`
function arguments, `make-graph` tables ...), because Azure Resource Graph is free and
cross-service queries are read-only. Only an empty plain string (`""` or `''`) is accepted,
followed by `.` and one of: Resources, ResourceContainers, SecurityResources, AdvisorResources,
AlertsManagementResources, AuthorizationResources, ComputeResources, HealthResources,
PolicyResources, ResourceChanges, ResourceContainerChanges, ServiceHealthResources,
TagResources, AppServiceResources, NetworkResources, KubernetesConfigurationResources,
ExtendedLocationResources, GuestConfigurationResources, MaintenanceResources,
PatchAssessmentResources, PatchInstallationResources, DesktopVirtualizationResources,
IoTSecurityResources, InsightsResources, RecoveryServicesResources (matched case-insensitively).
Any other `arg(...)` form, or another table after `arg("").`, is rejected with this list.
Whitespace and comments between the tokens are ignored. It is an Azure Monitor Preview feature:
results are capped at 1,000 rows, and a `join` with a Log Analytics table needs
`hint.remote=left|right` (`union` needs no hint). `target="adx"` is unchanged.

Limits: this is a guard, not a guarantee. It is a tokenizer-based text check, not a KQL parser.
It can reject harmless KQL (a column named like a non-Analytics table or a saved function; a
column named `search`, `find`, `join`, `lookup` or `union`; `x in (SomeColumn)`; a scalar
function missing from the built-in list; a tabular operator not on the allowlist; a table name in the wrong case; ASIM parsers and `_GetWatchlist()`), and could miss a
construct it does not know of: a table created or moved to another plan during the 5-minute
cache, a name used only as an argument of an ordinary built-in call, graph-match patterns (not modelled as sources), or a difference between its
tokenizer and the service's lexer in rare literal forms. For a server-enforced guarantee use an
identity with table-level RBAC limited to the Analytics tables and no Sentinel data lake roles,
and set Azure budget alerts on the Basic, Auxiliary and data lake meters. For ADX, whose stored
functions the client cannot see, add a callout policy denying the data lake and proxy hosts.

### Time range (Sentinel only)

Works like the Log Analytics portal's time picker:

| KQL has a time filter | `timespan` given | Result |
| --- | --- | --- |
| Yes | No | No API time range is sent ("set in query") |
| No | No | Last 1 day |
| No | Yes | `timespan` is used |
| Yes | Yes | Both apply (the narrower range wins) and a warning is logged |

A query counts as having a time filter when a `where` or `filter` clause references
`TimeGenerated` or `Timestamp`, a time function (`ago()`, `now()`, `datetime()`,
`todatetime()`, `startofday()` and the other `startof*`/`endof*` functions), or a `let` variable
assigned from one of those. Comments and string literals are ignored.

This is a heuristic. A filter it cannot see, such as one inside a stored function or saved
query, is not detected, so the 1-day default is applied on top of it. Pass `timespan`
explicitly in that case.

### Returns

The first result table as a `pandas.DataFrame`, or an empty DataFrame if the query returned no
tables. Sentinel datetime columns are UTC-aware. `df.attrs["kql_types"]` maps each column name
to its lowercase KQL type (`"long"`, `"dynamic"` ...), which `format_dataframe` uses.
`df.attrs["partial"]` is always a bool: True if Sentinel returned only a partial result (a warning
is issued and the data received is returned, so the frame may be incomplete), False otherwise,
including on ADX. A partial result is never cached. Nested `dynamic` values (dicts and lists) are
copies: changing them does not alter the cached result.

With `profile=True`, `df.attrs["profile"]` is the flat dict of query statistics (see
[Query profile](#query-profile)); without it the key is absent.

If the query ends in `| render <charttype> [with (...)]`, `df.attrs["visualization"]` is a dict
with the render spec for `render_dataframe`; with no `render` the key is absent. Both services are
normalised to the same shape: `"visualization"` is the lower-case chart type, and these keys are
present only when the render sets them: `"title"`, `"xtitle"`, `"ytitle"`, `"xcolumn"`, `"kind"`,
`"legend"`, `"xaxis"`, `"yaxis"`, `"ysplit"` (strings), `"ycolumns"`, `"series"`,
`"anomalycolumns"` (lists of column names), `"ymin"`, `"ymax"`, `"xmin"`, `"xmax"` (numbers) and
`"accumulate"` (`True`, only when set). It is set on the table it applies to (the first table on
Sentinel), also on a partial result, and is a copy: changing it does not alter the cached result.

On Sentinel, a `UserWarning` (and a WARNING log line) is also issued when the time range starts
more than a day before the Analytics retention (`retentionInDays`) of a table the query reads, for example a
120-day range on a table that keeps 90 days. Older rows are in long-term retention / the Sentinel
data lake, which these queries cannot read, so that part of the range returns no rows; the warning
names the table, the days kept and the cutoff date, and says when the data is beyond the total
retention too. It is advice only: nothing is skipped or raised, and it is not issued when the
time range is set in the query (`timespan` is `None`), when the retention is unknown, or on ADX.
It is issued before the result cache, so a cached repeat warns again. `exec_batch_query` warns
once per call for its whole range, not once per window.

### Errors

Known failures are raised as `QueryError` (or a subclass) with a message that explains the cause:

- Network failures (reset by peer, refused, timed out, DNS) raise `QueryConnectionError` and say
  what they usually mean.
- A KQL syntax or semantic error raises `QueryError` with one short message (`KQL syntax error at
  line 2, column 5: ...`) and a note showing the offending query line with a caret. The SDK
  traceback is not shown. In a batch the line number counts the user's query only.
- HTTP statuses (400, 401, 403, 404, 408, 413, 429, 5xx) and service error codes (Log Analytics
  `SyntaxError`, `SemanticError`, `PathNotFoundError`, `InsufficientAccessError`,
  `ResponsePayloadTooLarge`, timeouts; Kusto `BadRequest_SyntaxError`, `BadRequest_EntityNotFound`,
  limits exceeded, ...) add a hint. Partial Sentinel results get the same hint.
- A missing Azure CLI or an expired login says to install it or run `az login`.
- A query that ran out of time raises `QueryTimeoutError`: HTTP 504 or 408 (`GatewayTimeout`, or
  a timeout error code), on both targets, or a Sentinel request that has not been answered within
  `timeout` plus 30 seconds in total (the request is then abandoned; ADX has no such total
  deadline). It is not retried, as the same query would time out again.
- `exec_batch_query` retries `QueryTransientError` (throttling, connection errors, HTTP 502/503).
- With `raise_on_partial=True`, a partial Sentinel result raises `PartialResultError`.

An error nobody anticipated is logged at ERROR with its traceback to the `security_notebook_tools`
logger, and raised as a `QueryError` that names the operation and chains the original exception
(its traceback shows in the notebook). It is not retried. The log record is appended to
`notebooks.log` (see [Logging](#logging)). Configuration and cost guard errors (`ConfigurationError`), `KeyboardInterrupt`
and `SystemExit` are never wrapped.

#### Errors in the notebook

In a notebook, an exception that escapes a public function is shown as a card: a title, the
message, any notes (such as the KQL excerpt) and the full traceback collapsed under
"Traceback". Errors the package does not handle yet are titled "Unknown error" and ask you to
report them with the traceback. The exception is raised unchanged, so the cell still fails and
`Run All` stops. Outside a notebook the standard traceback is printed.

### Raises

- `ConfigurationError` (also a `ValueError`): `kql` is not a string or is blank, `timeout` is not a positive
  integer, `cache`, `raise_on_partial`, `debug` or `profile` is not a bool, `target` is unknown, `timespan` is not a positive
  `timedelta` or a `(start, end)` / `(start, timedelta)` tuple of datetimes with a positive length,
  `timespan` is combined with `target="adx"`, a required environment variable is unset or invalid,
  `SENTINEL_WORKSPACE_ID` and the workspace named by `SENTINEL_SUBSCRIPTION_ID`,
  `SENTINEL_RESOURCE_GROUP` and `SENTINEL_WORKSPACE_NAME` differ, an ADX
  management command is not `.show`, ADX KQL uses `cluster()`, `external_table()`,
  `externaldata` or a blocked plugin, or the Sentinel cost guard rejects the query.
- `QueryError`: the service rejected or failed the query (bad KQL, authorisation, timeout, ...),
  or the Sentinel table plans could not be verified (the query was then not sent). The message
  adds a hint for common HTTP statuses (401, 403, 504, ...). Two subclasses mark failures that
  may succeed if retried: `QueryThrottledError` (HTTP 429) and `QueryConnectionError` (the
  connection failed before a response arrived: reset by peer, refused, timed out, DNS; the
  message explains the likely cause). HTTP 502/503 raise `QueryTransientError`, their base
  class. `QueryTimeoutError` (HTTP 504/408 or a timeout error code, or on Sentinel no answer
  within `timeout` plus 30 seconds) is a `QueryError` that is not transient.
- `PartialResultError` (a `QueryError`): only with `raise_on_partial=True`, on Sentinel, when the
  result was partial. `partial_error` holds the service error and `partial_data` the list of
  DataFrames received so far, each with `attrs["partial"]` True, and `visualization` the raw
  `| render` spec the service sent with them (or `None`).

None of these classes is exported; catch `ValueError` for configuration problems, or `Exception`.

### Examples

```python
from datetime import datetime, timedelta
from security_notebook_tools import exec_query

df = exec_query("SigninLogs | take 100")  # last 1 day by default
df = exec_query("SigninLogs | where TimeGenerated > ago(7d)")  # set in query
df = exec_query("SigninLogs | take 100", timedelta(days=7))  # explicit range
df = exec_query("SigninLogs | take 100", (datetime(2026, 10, 1), timedelta(hours=6)))
df = exec_query("Events | take 100", target="adx", timeout=600)
df = exec_query(".show tables", target="adx")  # management command
```

## exec_query_file

```python
exec_query_file(
    path: str | os.PathLike[str],
    timespan: Timespan | None = None,
    *,
    target: Literal["sentinel", "adx"] = "sentinel",
    timeout: int = 300,
    cache: bool = True,
    raise_on_partial: bool = False,
    debug: bool = False,
    profile: bool = False,
) -> pandas.DataFrame
```

Run the KQL in a `.kql` file with `exec_query`. The file is read as UTF-8 on every call (a leading
byte order mark is dropped and line endings become LF), and its text is passed to `exec_query` with
the other arguments, so validation, the [cost guard](#cost-guard-sentinel-only), time range rules
and caching are the same. The cache is keyed by the KQL text, so an edited file runs as a new query.

### Parameters

| Name | Description |
| --- | --- |
| `path` | Path to the file, a `str` or `os.PathLike`. Its suffix must be `.kql` (case-insensitive). A relative path is resolved against the current working directory (the notebook's folder in Jupyter). |

`timespan`, `target`, `timeout`, `cache`, `raise_on_partial`, `debug` and `profile` are as for
[`exec_query`](#exec_query), and `target` onward are keyword-only.

### Returns

The DataFrame `exec_query` returns for the file's text.

### Raises

- `ConfigurationError` (also a `ValueError`): `path` is not a `str` or `os.PathLike`, does not end
  in `.kql`, cannot be read (missing, a directory, no permission) or is not valid UTF-8, or
  `exec_query` raises it for the file's text or the other arguments.
- `QueryError` and `PartialResultError`: as for [`exec_query`](#exec_query).

### Examples

```python
from security_notebook_tools import exec_query_file

df = exec_query_file("queries/failed_signins.kql")
df = exec_query_file("queries/events.kql", target="adx")
```

## exec_query_runs

```python
exec_query_runs(
    kql: str,
    runs: int,
    timespan: Timespan | None = None,
    *,
    target: Literal["sentinel", "adx"] = "sentinel",
    timeout: int = 300,
    warmup: int = 2,
    raise_on_partial: bool = True,
    debug: bool = False,
) -> list[pandas.DataFrame]
```

Run the same query several times, one after another, and return one DataFrame per run, for
[`compare_performance`](#compare_performance). Each run is profiled like `exec_query(...,
profile=True)`: it skips the local result cache, on ADX the service's results cache and on Sentinel
the Log Analytics response cache (`Cache-Control: no-cache`), so every run executes on the service.
The service's own data caches still warm up, so `warmup` unmeasured runs go first and are
discarded: they fill those caches so cold-cache runs do not skew the measurements. Warm-up runs count
against the service (and, for Sentinel, its query limits) like any run. No profile table is shown per
run. Validation, the [cost guard](#cost-guard-sentinel-only) and time range rules are the
same as for `exec_query`.

### Parameters

| Name | Description |
| --- | --- |
| `kql` | The KQL query, as for `exec_query`. |
| `runs` | How many times to run it: an `int` from 1 to 100 (a cap against a typo hammering the service). |
| `warmup` | Keyword-only. How many unmeasured, discarded runs to do first: an `int` from 0 to 100. Default 2. |
| `raise_on_partial` | Keyword-only. As for `exec_query`, but default `True`: a partial run would skew the timings, and Log Analytics counts it as a failure, so repeating it can get the query blocked for several minutes (`QueryCostError`). |

`timespan`, `target`, `timeout` and `debug` are as for [`exec_query`](#exec_query),
and `target` onward are keyword-only.

### Returns

A list of `runs` independent DataFrames in run order. Each has the attributes of
`exec_query(..., profile=True)` (see [Query profile](#query-profile)) and `df.attrs["run"]`, the
1-based run number (warm-up runs are not returned). If a run, warm-up included, fails its error is raised and no list is returned.

### Raises

- `ConfigurationError` (also a `ValueError`): `runs` is not an `int` from 1 to 100, `warmup` is not
  an `int` from 0 to 100, or `exec_query`
  raises it for the other arguments.
- `QueryError` and `PartialResultError`: as for [`exec_query`](#exec_query).

### Examples

```python
from security_notebook_tools import compare_performance, exec_query_runs

a = exec_query_runs("SigninLogs | take 100", 5)
b = exec_query_runs("SigninLogs | where ResultType == 0 | take 100", 5)
compare_performance(a, b, labels=["all", "success"])
```

## exec_batch_query

```python
exec_batch_query(
    kql: str,
    start: datetime | timedelta,
    end: datetime | None = None,
    *,
    interval: timedelta = timedelta(days=1),
    min_interval: timedelta | None = None,
    target: Literal["sentinel", "adx"] = "sentinel",
    timeout: int = 300,
    max_workers: int = 1,
    merge_on: str | Sequence[str] | None = None,
    agg_column: str | Sequence[str] | None = None,
    agg_func: str | Callable = "sum",
    cache: bool = True,
    raise_on_partial: bool = False,
    debug: bool = False,
    profile: bool = False,
) -> pandas.DataFrame
```

Run the same KQL once per consecutive time window and merge the results. The period is split
into `[start, start + interval)`, `[start + interval, start + 2 * interval)` ... with the last
window clipped to `end`. When the period is relative to now (`start` is a `timedelta` and `end`
is not given), the windows are cut at multiples of `interval` from 1970-01-01 UTC instead
(midnight UTC for the default 1 day), so the first window is clipped to `start` too and there
may be one window more; this lets a re-run reuse the cached windows in between. By default windows run sequentially, oldest first. With `max_workers`
above 1 the first window still runs alone (a bad query or configuration fails once, and the
client, credential and table-plan caches are warm), then the rest run in parallel on up to
`max_workers` threads; results are always in window order. The first failure stops the batch:
windows not yet started are skipped, running ones are waited for, and the error of the
lowest-numbered failed window is raised.

A window that fails with a transient error is retried up to 4 times: the service throttles it
(HTTP 429, "too many requests"), the connection drops before a response arrives (reset by peer,
timed out, DNS), or the service answers 502/503. The wait is a random time between 0 and 2, 4, 8
and 16 seconds (exponential backoff with full jitter, capped at 30 s), and a warning names the
reason each time; after that the window fails with an error that says it was retried. Other
errors (bad KQL, 401/403, a server-side timeout) are not retried. A connection that was reset or
timed out after the attempt had already run for at least half of `timeout` was cut off for being
too slow, not dropped by the network, so it counts as a timeout and is not retried either: the
error says how long the window ran and suggests a smaller `interval` or a larger `timeout`. A
timed-out window fails with a `QueryTimeoutError` (a `QueryError`).

With `min_interval` a window that times out (HTTP 504/408 or a timeout error code on either
target, no answer within `timeout` plus 30 seconds on Sentinel, or a connection reset after it
ran for half of `timeout`) is not failed but
split into two halves that run one after another, oldest first, each as a window of its own with
its own `BatchStart`, `BatchEnd` and API time range. A half that times out is split again, until
a half would be shorter than `min_interval`; then the batch fails with a `QueryTimeoutError` that
names the smallest window tried. Each split is logged at WARNING (window bounds, how long it
ran, the new size), never the KQL. The halves' rows are concatenated in time order, so the result
has the same shape as an unsplit run and goes through `merge_on`/`agg_column` unchanged. Use it
for a few heavy windows (old data is slower to scan) without shrinking `interval` for all of them.
With `cache=True` a window that timed out is remembered (keyed like the result cache, so
by query text, bounds and `timeout`) until `clear_cache()`, and a re-run splits it at once
instead of waiting for another timeout; the halves come from the result cache. `cache=False`
tries every window whole again. Without `min_interval` a window that times out fails the batch.

Each window's bounds are defined for the query by `let BatchStart = datetime("..."); let
BatchEnd = datetime("...");` added in front of your KQL. The window is half-open, so the KQL must
filter with `TimeGenerated >= BatchStart and TimeGenerated < BatchEnd` (any column or expression
instead of `TimeGenerated`; `BatchStart <= x` and `BatchEnd > x` also work), which counts a
boundary row once. This is checked on both targets before any query is sent: both comparisons
must appear (outside comments and strings) as conditions of a `where`, not under `or`, inside a
function call such as `not(...)` or in another operator such as `extend`, and any other comparison of `BatchStart` or
`BatchEnd` (`>`, `<=`, `==`, `!=`, `between`, or the wrong variable) is rejected, as is defining
either name yourself. Other uses, such as `extend WindowStart = BatchStart`, are fine. On Sentinel
each window is also sent as the API time range, so the 1-day default and the "set in query" rules
of `exec_query` do not apply. The Sentinel cost guard applies to every window. The windows differ
only in `BatchStart` and `BatchEnd`, so it checks the query, and reads the table plans, once for
the first window sent. That verdict lapses once the table plans it used are 5 minutes old, and
the next window is checked again, so a table moved to a billed plan during a long batch is
noticed. A new batch checks again.

Aggregations (`summarize`, `count`, `dcount`, `top` ...) run per window and by default are not
combined. Pass `merge_on` and `agg_column` (and optionally `agg_func`) to group the merged rows and
aggregate them, replacing the manual pandas step. This is correct for raw rows with any function.
For per-window `summarize` output use only functions that can be re-combined: `"sum"` of counts or
sums, `"min"` of mins, `"max"` of maxes. A mean of means, a sum of `dcount` or a `nunique` of
per-window values is wrong; `summarize` the sum and the count per window, re-aggregate both with
`"sum"`, then divide. Null keys are kept as their own group, as in KQL. The columns are checked
after the first window, so a typo fails before the other windows run.

### Parameters

| Name | Description |
| --- | --- |
| `kql` | The KQL query, a non-blank string. Do not define `BatchStart` or `BatchEnd` yourself. It must filter with `>= BatchStart` and `< BatchEnd` (see above), and with `target="adx"` it may not start with `.` (management commands). |
| `start` | A `datetime` (start of the period), or a `timedelta` meaning that long before `end`. Naive datetimes are taken to be UTC. |
| `end` | A `datetime` (end of the period, exclusive) or `None`; defaults to now in UTC. Naive datetimes are taken to be UTC. |
| `interval` | Window length, a `timedelta` (default 1 day); must be positive and give at most 10,000 windows. |
| `min_interval` | `None` (default): a window that times out fails the batch. A `timedelta`: split a window that times out into two halves, recursively, until a half would be shorter than this; then fail, naming the smallest window tried. Must be positive and not longer than `interval`. |
| `target` | `"sentinel"` (default) or `"adx"`. |
| `timeout` | Server-side timeout in seconds for each window (default 300); must be a positive `int`. |
| `max_workers` | Windows to run at once (default 1: one after another); an integer from 1 to 5. The cap is the Log Analytics limit of 5 concurrent queries per user; more only queue on the server, and the wait counts against `timeout`. ADX's concurrency limit is shared by everyone using the cluster, so a high value can throttle other users. |
| `merge_on` | Column name or names to group the merged rows by. Give it together with `agg_column`; non-empty, no overlap with `agg_column`. |
| `agg_column` | Column name or names to aggregate. Give it together with `merge_on`. |
| `agg_func` | How to aggregate every `agg_column` (default `"sum"`): a pandas `GroupBy.agg` function name (`"sum"`, `"min"`, `"max"`, `"mean"`, `"count"`, `"first"`, `"last"` ...) or a callable. An error without `agg_column`. |
| `cache` | If true (default), reuse a cached result for the same query and send nothing; if false, always run it and neither read nor write the cache. See [Caching](#caching). |
| `raise_on_partial` | Sentinel only; no effect with `target="adx"`. If true, a window whose result is partial (the service returned some data and an error) fails the batch with `PartialResultError` naming the window; it is not retried or split. Default false: the partial data is kept, the frame is marked (see Returns) and one notice summarises the partial windows. |
| `debug` | If true, also print this call's log records, at DEBUG and above, to the notebook cell's output while it runs, including the calls it makes (every window, also those run on worker threads). Default false. The lines are printed unredacted (debug output is not written to the file; be careful when sharing a notebook saved with debug output). See [Debug output](#debug-output-in-the-cell). |
| `profile` | If true, every window runs fresh (like `cache=False`) and a "Query profile (N windows)" summary of the batch and a table of its windows are shown; `df.attrs["profile"]` lists each window's statistics. Default false. See [Query profile](#query-profile). |

### Returns

With `merge_on` and `agg_column`: one row per distinct key sorted by the keys, with the `merge_on`
columns then the `agg_column` columns and a fresh index (if every window returned no columns, that
empty result is returned as is). `kql_types` keeps the key types; an aggregated column keeps its
type for `sum`, `min`, `max`, `first` and `last`, becomes `long` for `count`, `nunique` and `size`,
`real` for `mean`, `median`, `std` and `var`, and has no entry otherwise.

Otherwise, the non-empty window results concatenated in window order with a fresh index; if every
window is empty, the first window's empty result. `df.attrs["kql_types"]` comes from the windows'
results, adding columns that only later windows have. `df.attrs["visualization"]` (the `| render`
spec, see `exec_query`) is kept when every window that returned a table has the same one; it is
absent when there is no `render` or the windows disagree, and it is dropped by `merge_on` /
`agg_column`, which change the columns.

`df.attrs["partial"]` is always a bool: True if any Sentinel window returned only a partial
result, so the rows (and any totals from `merge_on`/`agg_column`) may be incomplete; False
otherwise, including on ADX. `df.attrs["partial_windows"]` is the list of `(start, end)` datetime
tuples (UTC, in time order) of those windows, empty if none; a window that was split after a
timeout is listed by its halves. Both are set on the aggregated frame too. After the batch one
notice states how many windows were partial and which (the first five are named), instead of one
per window. In IPython it is written to the cell's stderr as plain text, without the file, line
and source echo of a warning; elsewhere it is a `UserWarning`.

With `profile=True`, `df.attrs["profile"]` is a list with one dict per window that returned a
result (sub-windows from `min_interval` splits included), sorted by window start. See
[Query profile](#query-profile).

### Raises

* `ConfigurationError`: `kql` is not a string or is blank, `start` is not a datetime or
  timedelta, `end` is not a datetime or `None`, `interval` is not a positive `timedelta`,
  `min_interval` is not a positive `timedelta` or is longer than `interval`,
  `timeout` is not a positive integer, `cache`, `raise_on_partial`, `debug` or `profile` is not a bool, `max_workers` is not an integer
  from 1 to 5, `start` is not before `end`, `interval` cuts the range into more than 10,000 windows,
  `target` is unknown, the ADX KQL is a management command, the KQL lacks `>= BatchStart` or
  `< BatchEnd`, compares them in another form or defines them (checked before any query),
  `merge_on`/`agg_column` are not given together, empty, not column names, repeated or
  overlapping, `agg_func` is invalid or given without `agg_column`, a named column is missing from
  the result, the aggregation fails, or
  any configuration or cost guard error `exec_query` raises. It is also a `ValueError`.
* `QueryError`: a window failed (including one that still failed transiently after its retries,
  which the message says); the message names the window (number, total, bounds) and the original
  error is chained. A window that timed out (HTTP 504/408 or a timeout error code, no answer
  within `timeout` plus 30 seconds on Sentinel, or a connection reset after the window ran for
  half of `timeout`) fails with the
  subclass `QueryTimeoutError`, without retries (unless `min_interval` splits it; the final error
  then names the smallest window tried).
* `PartialResultError` (a `QueryError`): only with `raise_on_partial=True`, on Sentinel, when a
  window's result was partial. The message names the window; `partial_error`, `partial_data` and
  `visualization` are those of the window's error. The window is not retried.

### Examples

```python
from datetime import datetime, timedelta
from security_notebook_tools import exec_batch_query

kql = "SigninLogs | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd | take 1000"
df = exec_batch_query(kql, timedelta(days=30))  # last 30 days, one query per day
df = exec_batch_query(kql, datetime(2026, 1, 1), datetime(2026, 2, 1), interval=timedelta(hours=6))
df = exec_batch_query(kql, timedelta(days=30), max_workers=3)  # up to 3 days at once
df = exec_batch_query(  # halve windows that time out, down to 1 hour
    kql, timedelta(days=90), interval=timedelta(days=5), min_interval=timedelta(hours=1)
)
kql = (
    "SigninLogs | where TimeGenerated >= BatchStart and TimeGenerated < BatchEnd"
    " | summarize n = count() by UserPrincipalName"
)
df = exec_batch_query(
    kql, timedelta(days=30), merge_on="UserPrincipalName", agg_column="n"
)  # one row per user
```

## Row count

Once the package is imported in a notebook, `display(df)` (or `df` as the last expression of a
cell) shows the row count, such as `1,234 rows`, above the table. This applies to every
`pandas.DataFrame` in the kernel, not only query results; outside IPython nothing changes.
`format_dataframe` and each table of `format_dataframe_by` show the count as a caption above the
table, or `Showing the first N of M rows.` when `max_rows` cuts it.

## format_dataframe

```python
format_dataframe(
    df: pandas.DataFrame,
    *,
    max_rows: int | None = 1000,
    debug: bool = False,
) -> pandas.io.formats.style.Styler
```

Format a query result for display in a notebook. Jupyter renders the returned `Styler` as an
HTML table when it is the last expression in a cell. Values are shown the way Kusto returns
them, by each column's KQL type from `df.attrs["kql_types"]` (set by `exec_query`):

- `long` and `int` as integers, also when nulls made pandas store them as floats.
- `real` as the shortest float that round-trips.
- `bool` as `true` or `false`.
- `datetime` as ISO 8601, with `Z` for UTC.
- `timespan` as `[d.]hh:mm:ss[.fffffff]`.
- `dynamic` as single-line JSON (a list stays a list, an object an object).

Columns with no recorded type (for example ones you added) are typed from their dtype and
values. Nulls are empty cells. Text is left-aligned and numbers (`int`, `long`, `real`,
`decimal`) are right-aligned, headers included. Cells never wrap and columns have no maximum
width, so wide tables scroll horizontally. All text is HTML-escaped, including column headers
(every level of a `MultiIndex`), index labels and index and column names, which can come from
untrusted data (for example a value that became a header through `pivot_dataframe`). An unnamed
index is hidden. The DataFrame is not modified.

The `Total` row and columns of a `pivot_dataframe(..., totals=True)` result are bold and set off
by a rule, the row also by a shaded background. They are found from `df.attrs["pivot_totals"]`,
not by name, so an ordinary row or column that is called or contains `Total` looks like any
other. The marking survives filtering, sorting and selecting columns; the row loses it once its
index label changes (for example after `reset_index`) or `max_rows` cuts it off.

Numbers (`int`, `long`, `real`, `decimal`) have the integer part split into groups of three
digits with spaces, so `1000000000.00000` is shown as `1 000 000 000.00000`. The fraction is not
grouped, and a `real` shown in exponent form (`1e+20`) is left as it is.

| Name | Description |
| --- | --- |
| `df` | The DataFrame to format, usually the result of `exec_query`. |
| `max_rows` | Show at most this many rows (default 1000), with a caption giving the total. `None` shows every row. Rendering very large tables can make a notebook slow. |
| `debug` | If true, also print this call's log records, at DEBUG and above, to the notebook cell's output while it runs. Default false. The lines are printed unredacted (debug output is not written to the file; be careful when sharing a notebook saved with debug output). See [Debug output](#debug-output-in-the-cell). |

`max_rows` and `debug` are keyword-only. `ValueError` is raised if `df` is not a DataFrame, `debug` is not a bool, or `max_rows` is not a
positive integer or `None`.

```python
from security_notebook_tools import exec_query, format_dataframe

df = exec_query("SigninLogs | take 100")
format_dataframe(df)  # at most 1000 rows, with a caption
format_dataframe(df, max_rows=None)  # every row
```

## format_dataframe_by

```python
format_dataframe_by(
    df: pandas.DataFrame,
    key,
    *,
    columns: str | Sequence[str] | None = None,
    max_rows: int | None = 1000,
    debug: bool = False,
) -> SplitTables
```

Show one headed, formatted table per distinct value of a column, in one notebook cell output.
Jupyter renders the returned object when it is the last expression in a cell; elsewhere, pass it
to `display`. `to_html()` returns the HTML.

Each heading is the value, rendered like a cell of its KQL type and HTML-escaped. Each table holds
that value's rows without the `key` column, formatted as by `format_dataframe`. Values appear in
order of first appearance, so a query's `order by` decides the order, and row order is kept. Rows
with a null `key` are grouped under `(null)` and empty strings under `(empty)`, so no row is
dropped. A `df` with no rows renders as `No rows.`. The DataFrame is not modified.

| Name | Description |
| --- | --- |
| `df` | The DataFrame to split, usually the result of `exec_query`. |
| `key` | The column to split on. |
| `columns` | The column name(s) to show in each table, in this order. `None` (default) shows every column but `key`. |
| `max_rows` | Show at most this many rows per table (default 1000), with a caption giving that table's total. `None` shows every row. |
| `debug` | Same as for [`format_dataframe`](#format_dataframe). |

`columns`, `max_rows` and `debug` are keyword-only. `ValueError` is raised if `df` is not a
DataFrame, `key` or a name in `columns` does not name exactly one column, a name in `columns` is
repeated, `debug` is not a bool, or `max_rows` is not a positive integer or `None`.

```python
from security_notebook_tools import exec_query, format_dataframe_by

df = exec_query("SigninLogs | project ResultType, UserPrincipalName, AppDisplayName")
format_dataframe_by(df, "ResultType")
format_dataframe_by(df, "ResultType", columns=["UserPrincipalName"])
```

## render_dataframe

```python
render_dataframe(
    df: pandas.DataFrame,
    *,
    title: str | None = None,
    hidden: str | Iterable[str] | None = None,
    debug: bool = False,
) -> plotly.graph_objects.Figure
```

Draw the chart a query asked for with `| render <charttype>`, from `df.attrs["visualization"]`
(see `exec_query`'s Returns). Needs the optional extra: `pip install "security-notebook-tools[charts]"`
(Plotly is imported only when this is called). Jupyter renders the returned figure when it is the
last expression in a cell. The DataFrame is not modified.

Defaults follow the KQL `render` operator: x is `xcolumn` or the first column (for `timechart`
the first datetime column); y is `ycolumns` or every numeric column other than x; `series`, or the
remaining non-numeric columns, split the data into one trace per value.

| Chart type | Drawn as |
| --- | --- |
| `timechart`, `linechart` | Lines, sorted by x. |
| `areachart` | Filled lines; `kind=stacked` or `stacked100` stacks them. |
| `stackedareachart` | Stacked areas (`kind=stacked100` for percentages). |
| `columnchart` | Vertical bars; `kind` default or unstacked groups, `stacked` stacks, `stacked100` stacks to 100%. |
| `barchart` | Horizontal bars, same `kind`s. The x column runs along the vertical axis. |
| `piechart` | The x column labels the slices, the first y column sizes them. |
| `scatterchart` | Markers. |
| `anomalychart` | Lines, plus a marker on the first y column wherever an `anomalycolumns` column of the same row (or array element, for `make-series`) is not zero. |
| `card` | The first cell of the first row, as a number indicator or text. |
| `table` | A Plotly table of the whole frame. |

A `make-series` result (one row per series, with the x axis and every aggregate as an array) is
expanded first: the x, y and anomaly arrays of each row are exploded together, so a row of `n`
points becomes `n` rows, and scalar columns such as the `by` key become the series. Arrays in a
row must have equal lengths. A chart may have at most 100 traces (series values times y columns);
more raises `ConfigurationError` suggesting `top` or `where` in the query to reduce the series.
String categories are always drawn on a category axis, so `"0"` or `"2024-05"` are not read as
numbers or dates. A named `ycolumns` column with no numeric values raises `ConfigurationError`.

Honoured properties: `title`, `xtitle`, `ytitle`, `legend=hidden`, `ymin` and `ymax` (both
needed; `log` axes need positive limits), `xmin` and `xmax` (numeric x, both needed), `xaxis` and
`yaxis` (`log` or `linear`; in a `barchart`, `xaxis` is the category axis) and `accumulate`.
`ysplit` is ignored. Any other chart type (`pivotchart`, `ladderchart`, `timepivot`, `3Dchart`,
`treemap`, `sankey`, `plotly` ...) raises `ConfigurationError`; figure JSON found in the data is
never interpreted.

`title` sets the chart's title, replacing any `title` in the render properties, and is escaped
like them. `title=""` draws no title.

`hidden` starts legend entries switched off: they are left out of the chart but stay in the
legend, and clicking one draws it. Name an entry exactly as the legend shows it: a y column
(`Count`), a series value (`fail`), both when there are several y columns (`fail: Count`), or a
slice of a `piechart`. The legend is always shown when an entry is hidden, even with
`legend=hidden`. A name the legend does not have warns and is otherwise ignored, because a series
value can be absent from one run of a query. `card` and `table` have no legend.

Every string from the data, the column names or the render properties is HTML-escaped (`&`, `<`,
`>`) before Plotly sees it. Plotly would otherwise interpret `<a href>`, `<b>`, `<br>` and
`<span style>` in titles, tick labels, legend entries and hover text.

Charts use a dark theme with the Dracula colours. If `plotly.io.templates.default` has been changed
from Plotly's own `"plotly"`, that template is used instead. For a light chart, call
`fig.update_layout(template="plotly")` on the returned figure. The legend sits underneath the chart
whichever template is used; `fig.update_layout(legend=...)` moves it.

| Name | Description |
| --- | --- |
| `df` | A result with `attrs["visualization"]`, usually from `exec_query`. |
| `title` | The chart's title. Default none, which keeps the render's `title`, if any. |
| `hidden` | A legend entry, or a list of them, to start switched off. Default none. |
| `debug` | If true, also print this call's log records, at DEBUG and above, to the notebook cell's output while it runs. Default false. The lines are printed unredacted. See [Debug output](#debug-output-in-the-cell). |

`title`, `hidden` and `debug` are keyword-only. `ValueError` is raised if `df` is not a DataFrame,
`title` is not a string, `hidden` is not a string or an iterable of strings, or `debug` is not a
bool. `ConfigurationError` is raised
if `df` has no `attrs["visualization"]`, its chart type is
not supported, a column named by the render is not in `df`, no numeric column can be plotted, or
Plotly is not installed (the message gives the install command), or the chart would have more than
100 traces.

```python
from security_notebook_tools import exec_query, render_dataframe

df = exec_query("SigninLogs | summarize n = count() by bin(TimeGenerated, 1h) | render timechart")
render_dataframe(df)
render_dataframe(df, title="Sign-ins per hour")
render_dataframe(df, hidden="n")  # starts switched off; click "n" in the legend to draw it
```

## pivot_dataframe

```python
pivot_dataframe(
    df: pandas.DataFrame,
    index: str | Sequence[str],
    columns: str | Sequence[str],
    values: str | Sequence[str] | None = None,
    *,
    agg_func: str | Callable[..., Any] = "sum",
    fill_value: Any = None,
    totals: bool = False,
    max_columns: int | None = 100,
    debug: bool = False,
) -> pandas.DataFrame
```

Pivot a query result: one row per distinct `index` key, one column per distinct `columns` key.
Without `values` the cells count the rows of each combination (missing combinations are 0, typed
`long`). With `values` the cells aggregate those columns with `agg_func`; missing combinations are
null unless `fill_value` is given. Null keys are kept as their own group and rows and columns are
sorted by key.

The result is a flat DataFrame with a new `RangeIndex`: the `index` columns first (as regular
columns), then one column per distinct `columns` key. Headers are strings: the key as text, `(null)`
for a null key, several `columns` joined with `_`, and prefixed `<value>_` when there are several
`values`. A header that equals an `index` column or another header raises an error. The result's
`kql_types` carry the `index` columns' original types and the cells' aggregated type (`count` and
`nunique` are `long`, `mean`, `median`, `std` and `var` are `real`, `sum`, `min`, `max`, `first`
and `last` keep the value's type, and a callable is left untyped), so it goes straight into
`format_dataframe`. With `totals=True`, `df.attrs["pivot_totals"]` records the total columns, the
total row's index label (`None` if there are no rows) and the column holding its `Total` label,
as `{"columns": [...], "row": ..., "label_column": ...}`; `format_dataframe` uses it to make the
totals stand out. `df` is not modified, and a `df` with no rows gives just the `index` columns
(and `Total` if requested). If `df` has `attrs["partial"]` or `attrs["partial_windows"]`, they are
copied to the result, so a pivot of a partial result stays marked.

| Name | Description |
| --- | --- |
| `df` | The DataFrame to pivot, usually the result of `exec_query`. |
| `index` | Column name or names whose distinct values become the rows. |
| `columns` | Column name or names whose distinct values become the new columns. |
| `values` | Column name or names to aggregate. `None` (default) counts rows. |
| `agg_func` | A pandas aggregation name (`"sum"` by default, `"mean"`, `"max"`, `"nunique"`, ...) or a callable. Not allowed without `values`. |
| `fill_value` | Cell value for combinations with no rows. Not allowed without `values`. |
| `totals` | Add a `Total` column and a `Total` row (named in the first `index` column), aggregated with the same function over the underlying rows. With several `values` the total columns are `<value>_Total`. |
| `max_columns` | Raise instead of building more than this many value columns (totals not counted). Default 100; `None` disables. |
| `debug` | If true, also print this call's log records, at DEBUG and above, to the notebook cell's output while it runs. Default false. The lines are printed unredacted (debug output is not written to the file; be careful when sharing a notebook saved with debug output). See [Debug output](#debug-output-in-the-cell). |

`agg_func`, `fill_value`, `totals`, `max_columns` and `debug` are keyword-only. It raises `ValueError`
(`ConfigurationError`) if a name is empty, repeated, used in more than one of `index`, `columns` and
`values` or missing from `df` (the message lists the available columns); if `agg_func` or
`fill_value` is given without `values`; if `agg_func` is not a non-empty string or a callable; if
`max_columns` is not a positive integer or `None`, or the pivot would exceed it; if `totals` or `debug` is not a bool; if headers
collide; or if pandas cannot aggregate.

```python
from security_notebook_tools import exec_query, format_dataframe, pivot_dataframe

df = exec_query("SigninLogs | project UserPrincipalName, ResultType, AppDisplayName")
format_dataframe(pivot_dataframe(df, "UserPrincipalName", "ResultType"))  # sign-in counts
format_dataframe(
    pivot_dataframe(df, "UserPrincipalName", "ResultType", "AppDisplayName", agg_func="nunique")
)  # distinct apps per user and result
```

## merge_dataframe

```python
merge_dataframe(
    df: pandas.DataFrame | Sequence[pandas.DataFrame],
    merge_on: str | Sequence[str],
    agg_column: str | Sequence[str],
    agg_func: str | Callable[..., Any] = "sum",
    *,
    debug: bool = False,
) -> pandas.DataFrame
```

Merge rows that share a key: group by `merge_on` and aggregate `agg_column`. This is the
`merge_on`/`agg_column`/`agg_func` step of [`exec_batch_query`](#exec_batch_query) on data you
already have, for example several `exec_query` results over different periods or workspaces, a
cached batch you want to combine another way, or any DataFrame. No query is run.

A list of DataFrames is first concatenated in order, as the windows of a batch are: frames with no
rows are skipped, and `kql_types` is combined (the first frame that has a column sets its type).
The rows are then grouped by `merge_on` and every `agg_column` is aggregated with `agg_func`. Null
keys are kept as their own group, as in KQL. Other columns are dropped. `df` is not modified.

The same caveat as for batches applies to rows that are already aggregates: re-combine them only
with functions that compose (`"sum"` of counts or sums, `"min"` of mins, `"max"` of maxes). A mean
of means, a sum of `dcount` or a `nunique` of per-period values is wrong; for an average, aggregate
the sum and the count with `"sum"` and divide in pandas.

The result has one row per distinct key sorted by the keys, with the `merge_on` columns then the
`agg_column` columns and a fresh index. If the (concatenated) input has no columns at all, an empty
copy is returned as is. `kql_types` keeps the key types; an aggregated column keeps its type for
`sum`, `min`, `max`, `first` and `last`, becomes `long` for `count`, `nunique` and `size`, `real`
for `mean`, `median`, `std` and `var`, and has no entry otherwise. `attrs["partial"]` is always
set: True if any input had it True, else False. `attrs["partial_windows"]` is carried over if an
input had it.

| Name | Description |
| --- | --- |
| `df` | A DataFrame, or a list (any sequence) of DataFrames, usually `exec_query` or `exec_batch_query` results. |
| `merge_on` | Column name or names to group the rows by. Must be non-empty and share no column with `agg_column`. |
| `agg_column` | Column name or names to aggregate. |
| `agg_func` | How to aggregate every `agg_column` (default `"sum"`): any pandas `GroupBy.agg` function name (`"sum"`, `"min"`, `"max"`, `"mean"`, `"count"`, `"first"`, `"last"` ...) or a callable. |
| `debug` | If true, also print this call's log records, at DEBUG and above, to the notebook cell's output while it runs. Default false. The lines are printed unredacted (debug output is not written to the file; be careful when sharing a notebook saved with debug output). See [Debug output](#debug-output-in-the-cell). |

`debug` is keyword-only. It raises `ValueError` (`ConfigurationError`) if `df` is not a DataFrame or
a non-empty sequence of DataFrames; if `merge_on` or `agg_column` is empty, not column names,
repeated or overlapping; if `agg_func` is not a name or callable; if `debug` is not a bool; if a
named column is not in the DataFrame; or if pandas cannot aggregate.

```python
from datetime import datetime
from security_notebook_tools import exec_query, merge_dataframe

kql = "SigninLogs | summarize n = count() by UserPrincipalName"
jan = exec_query(kql, timespan=(datetime(2026, 1, 1), datetime(2026, 2, 1)))
mar = exec_query(kql, timespan=(datetime(2026, 3, 1), datetime(2026, 4, 1)))
both = merge_dataframe([jan, mar], "UserPrincipalName", "n")  # one row per user
raw = exec_query("SigninLogs | project UserPrincipalName, AppDisplayName")
apps = merge_dataframe(raw, "UserPrincipalName", "AppDisplayName", "nunique")  # apps per user
```

## compare_performance

Compare the query-performance statistics of two or more queries side by side.

```python
compare_performance(
    *queries: pd.DataFrame | Sequence[pd.DataFrame],
    labels: Sequence[str] | None = None,
    debug: bool = False,
) -> Styler
```

Run each query with `profile=True` first, or with [`exec_query_runs`](#exec_query_runs) for several
runs. Each argument is one query: a DataFrame (one run) or a non-empty list or tuple of DataFrames
(several runs of the same query). A query's value for a metric is the median over its runs (runs
without the metric are ignored). Rows are grouped by section (Time, CPU, Memory, Data scanned,
Cache, Network, Result); a row no query reports is left out. A batch
result is totalled over its windows (like the batch summary) and has no wall time, and is then
medianed with the other runs. The frames are not modified.

| Name | Description |
| --- | --- |
| `*queries` | Two or more queries: each a DataFrame or a list or tuple of DataFrames from `exec_query`, `exec_query_file`, `exec_query_runs` or `exec_batch_query` called with `profile=True`. |
| `labels` | Optional column names: one non-empty, distinct string per query, in argument order. Default "Query 1" ... "Query N". |
| `debug` | If true, also print this call's log records, at DEBUG and above, to the notebook cell's output while it runs. Default false. The lines are printed unredacted. See [Debug output](#debug-output-in-the-cell). |

`labels` and `debug` are keyword-only.

### Returns

A pandas `Styler` with the caption "Query performance comparison", styled like
[`format_dataframe`](#format_dataframe) (right-aligned numbers, borders, zebra rows, escaped
headers). Its `.data` is the numeric DataFrame: a (Section, Metric) row index and, per query, a `(label, Value)`
column (the median). A query given as two or more runs also has `(label, Spread)`: max minus min
across the runs, as a percent of the median, or in percentage points for cache hit rates (NaN with
fewer than two runs having the metric, or a median of 0 and a nonzero range). Every query has
`(label, vs best)`: the change of its median from the best median of the row (the lowest, or the
highest for cache hit rates), as a relative change in percent of the best, or as a difference in
percentage points for cache hit rates. It is 0 for the best query, and NaN (blank) for neutral rows,
rows where fewer than two queries have a value, and when the best is 0 and the value is not. When
any query has more than one run, a neutral `Result / Runs` row gives each query's run count. Cache
hit rows are higher-is-better, Result rows are neutral, everything else is lower-is-better. In the
display, a change from the best is red when the query's run range (min to max) overlaps the range
of none of the best queries (ties are possible); an overlapping change is within run-to-run noise
and stays uncoloured. A query with fewer than two runs has no range, so its change is always
red. The best value of a row is bold, and also green when it is the only best and its run range
overlaps that of no other query (a clear winner); spreads are not coloured.

In a notebook, a short analysis follows the table (the `Styler` renders it in `_repr_html_`;
`to_html()` stays the table only). A query clearly beats another on a row when its median is
better and its run range does not overlap the other's (a single run has no range, so any
difference counts). Each category (a section with directional rows) goes to the query with the
highest clear wins minus clear losses, if it has a clear win; otherwise it reads "no clear winner
(within run-to-run noise)" or "tie between ...". Each category won scores points: Time and CPU 2,
Data scanned, Memory and Network 1, Cache 0 (cache hits reflect earlier queries, not this query),
so a Cache line is marked "(not counted overall)". The overall line names the query with the most
points, lists the categories other queries win, or reports a tie or no clear best. A note appears
when a query ran once.

### Raises

`ConfigurationError` (also a `ValueError`) if fewer than two queries are given, an argument is
neither a DataFrame nor a list of them, a list is empty or holds a non-DataFrame, a frame has no
profile (the message names the argument and, in a list, the run), `labels` is not a sequence of
non-empty distinct strings (a bare `str` is rejected) with one item per query, or `debug` is not a
bool.

```python
from security_notebook_tools import compare_performance, exec_query_runs

a = exec_query_runs("SigninLogs | take 100", 5)
b = exec_query_runs("SigninLogs | where ResultType == 0 | take 100", 5)
compare_performance(a, b, labels=["all", "success"])
```

## clear_cache

```python
clear_cache() -> None
```

Forget every cached query result, and also the cached clients, credentials and table plans, so
the next query starts fresh (new sign-in check, new cost guard lookup). See [Caching](#caching).

```python
from security_notebook_tools import clear_cache

clear_cache()
```

## Caching

Query results are cached in memory, on by default, for `exec_query` and for each window of
`exec_batch_query`. Up to 32 distinct `exec_query` queries are kept (`functools.lru_cache`); the
least recently used are dropped first. Batch windows are kept apart from those (see **Batch**
below).

- **Key:** the target, the connection settings (Sentinel: workspace ID, resource ID and tenant;
  ADX: cluster, tenant and database), the exact KQL text, the resolved time range and the timeout.
  Changing any of them is a miss.
- **Relative time ranges are not re-evaluated.** A `timedelta` (including the default last 1 day)
  is resolved when the query first runs; a hit returns the data from then, not from now. Pass
  absolute datetimes, or `cache=False`, when you need current data.
- **Not cached:** failures and partial Sentinel results. ADX `.show` commands are cached.
- **ADX service cache.** With `cache=True` an ADX query is also sent with
  `query_results_cache_max_age`, so the service may answer from its own
  [query results cache](https://learn.microsoft.com/kusto/query/query-results-cache), for example
  when a batch is re-run in a new kernel. It accepts a result at most 5 minutes old and never one
  from before the last `clear_cache()`; `cache=False` does not use it. `target="sentinel"` has no
  such option.
- **Row limits.** An ADX query asks for up to 10,000,000 rows and 2 GB (`truncationmaxrecords`,
  `truncationmaxsize`) instead of the default 500,000 rows and 64 MB; past that the query fails.
  A workspace URL may still apply its own lower limit. A `target="sentinel"` query is limited by
  the service to 500,000 rows and 64 MB compressed; past that the result is partial. Use
  `exec_batch_query` to get more.
- **Long queries.** Sentinel connections send TCP keepalive probes every 30 seconds while they
  wait, so a firewall, NAT or load balancer does not drop a query that runs for the full
  `timeout` (up to the service maximum of 600 seconds). The ADX SDK does the same.
- **Copies:** each call gets its own copy, including nested `dynamic` dicts and lists, so changing
  the returned DataFrame does not affect the cache.
- **Not keyed on the account.** The key has no signed-in `az` account in it. After `az login` as a
  different account, or a change to your permissions, call `clear_cache()`, or a hit returns data
  fetched under the earlier access.
- **A hit sends no query**, so nothing is billed and the cost guard check is not needed. An
  INFO log line says the result came from the cache. On Sentinel the retention warning is still
  checked, which re-reads the table plans (an ARM read, not billed) once they are 5 minutes old.
- **Batch:** each window is cached separately, so re-running `exec_batch_query` after a failure
  or an interrupt (including `KeyboardInterrupt`) reuses the windows that already succeeded and
  runs only the rest: all of them with the same absolute `start` and `end`, and with a range
  relative to now (`start` a `timedelta`, no `end`) every window except the first and last, which
  move with now. Such a range is cut on a fixed `interval` grid so the windows in between stay
  the same. Windows are not counted against the 32 above: every window of the 4 most recently run
  batch queries (same target, connection, KQL and `timeout`) is kept, however many windows there
  are, and the least recently run batch query is dropped first. Once a batch query succeeds, only
  the windows of that run are kept for it (not those of other ranges it was run over before), so
  the memory used is about that of its 4 most recent merged results.

Use `cache=False` for one fresh call, or `clear_cache()` to drop everything. Large results stay
in memory until evicted or cleared, so use `cache=False` or call `clear_cache()` for very large
pulls.

```python
df = exec_query("SigninLogs | take 100")  # runs the query
df = exec_query("SigninLogs | take 100")  # served from the cache, no query
df = exec_query("SigninLogs | take 100", cache=False)  # runs again
```

## Logging

Every log record at INFO and above is appended to `notebooks.log` in your project root. Nothing
is printed to the notebook cell unless you ask for it with `debug=True` (see
[Debug output](#debug-output-in-the-cell)); errors that cannot be recovered from still reach the cell as
exceptions. The project root is the first directory, walking up from the current working
directory, that contains `.git` or `pyproject.toml`. The walk stops at your home directory (it
never looks above it), and the working directory itself is used if no marker is found by then.
The path follows `os.chdir`, and the file is created, with permissions 0600, when the first record
is written. It is opened without following symbolic links, and records are dropped silently
unless it is a regular file you own with a single link. An existing file with group or other
permission bits is set to 0600 when opened. Add `notebooks.log` to your `.gitignore`.

Each line is an RFC 3339 UTC timestamp with milliseconds, the level, the logger name, the
notebook in brackets and the message; tracebacks follow on the next lines:

```
2026-10-23T14:03:12.345Z INFO security_notebook_tools.sentinel [hunt.ipynb]: Running Sentinel query ...
```

The notebook is the file name (without its directory) of the notebook the kernel runs, so lines
from several notebooks writing to the same `notebooks.log` can be told apart. It is looked up on
every record: VS Code's `__vsc_ipynb_file__` variable, then ipykernel's `__session__` variable,
then the `JPY_SESSION_NAME` environment variable set by Jupyter Server 2.0 and later. Characters
other than letters, digits, space and `_.+()-` become `?`, and the name is cut to 64 characters.
When none of these is set (a plain script or IPython console) the ` [<notebook>]` part is left
out and the line looks as before. The `debug=True` cell output shows it too.

If the file cannot be opened or written, the record is dropped silently; logging never breaks a
query. The records come from these loggers:

| Logger | Emits |
| --- | --- |
| `security_notebook_tools` | Parent of all the below; does not propagate to the root logger (see below) |
| `security_notebook_tools.query` | `exec_query` entry and result summary, result cache hit, miss and bypass, `clear_cache` |
| `security_notebook_tools.batch` | `exec_batch_query` entry and summary, each window, retries, fail-fast, pandas merge and aggregation |
| `security_notebook_tools.sentinel` | Client creation, the Log Analytics call and the pandas conversion (with durations), partial results |
| `security_notebook_tools.adx` | Kusto client creation, the Kusto call and the pandas conversion (with durations) |
| `security_notebook_tools.auth` | Credential creation (tenant masked) |
| `security_notebook_tools.config` | Where each setting came from (DEBUG only; never the value) |
| `security_notebook_tools.timerange` | Time range decisions ("set in query", default, both applied) |
| `security_notebook_tools.tablepolicy` | Cost guard: Azure Resource Manager requests (method, host, path), table plan fetch with page count, tables read by an accepted query |
| `security_notebook_tools.format` | `format_dataframe` and `format_dataframe_by` entry and summary, the pandas Styler |
| `security_notebook_tools.pivot` | `pivot_dataframe` entry and summary, the pandas steps |
| `security_notebook_tools.merge` | `merge_dataframe` entry and summary, the pandas steps |
| `azure` (and `azure.core`, `azure.identity` ...) | WARNING and above from the Azure SDKs, written by the same handler; their levels are not changed |

Levels:

| Level | Meaning |
| --- | --- |
| DEBUG | Internal detail: cached client, credential or table policy reused, the start of each dependency call. Never written to the file. |
| INFO | An operation starting or completing: a public function's entry and result summary (rows, columns, duration), result cache hit, miss or bypass, client or credential created, each dependency call completing with its duration, cost guard passed, table policy fetched, `clear_cache`. |
| WARNING | Recoverable or refused: a dependency call that failed (exception type and redacted message, no traceback), each batch retry, partial results (in a batch, each partial window), a call rejected by validation or the cost guard (`ConfigurationError`). |
| ERROR | The operation failed and an exception reaches you. Logged once per failed public call, at the public function. An unanticipated error is logged once, with a traceback. |

The `security_notebook_tools` logger does not propagate to the root logger: its DEBUG records
carry raw KQL, identifiers and tracebacks, so a `logging.basicConfig` call or a root handler
(such as a log shipper) does not receive the package's records, not even without `debug=True`. To
capture them, attach a handler to the `security_notebook_tools` logger; it then sees every record,
DEBUG included, unredacted, and where that goes is up to you. Setting
`logging.getLogger("security_notebook_tools").propagate = True` restores the routing to the root
logger, with the same caveat. `notebooks.log` is unaffected.

Warnings and errors from the Azure SDK loggers (`azure.*`) now go only to `notebooks.log`; the
notebook cell's stderr no longer shows them.

What is never logged: KQL text (only `kql=hmac:<12 hex> len=<n>`, an HMAC under a random key that
exists only for the running process, so fingerprints compare within a session but cannot be
guessed from), result values and DataFrame contents, environment variable values, HTTP headers,
bodies and query strings, tokens, credentials, request properties, the notebook namespace, and a
`timespan` value (only a duration or dates are logged, otherwise
`<TypeName>`). Workspace, cluster host and database names are masked (`co…(len 12)`), and fields
are written only as plain numbers, dates and short identifier-like strings. SDK error messages
are best effort: shortened to 200 characters, with quoted text (`'…'`, `"…"`, backticks, `b'…'`),
known secret shapes and identifiers removed; unquoted fragments of a message may remain.
The file formatter redacts every line as a backstop: JWTs and bearer tokens, `Authorization`
values, URL query strings, `sig=`, `code=`, `token=`, `access_token=`, `client_secret=`,
`password=`, `key=` and `AccountKey=` values, email addresses, IPv4 and IPv6 addresses, GUIDs
(only the first four hex digits are kept), the subscription, resource group and workspace
segments of Azure resource paths, cookies and API key headers, and user names in home
directories. Line breaks in a message are escaped, so one record is one line, and control characters (ESC and
other C0/C1 controls, DEL) and bidirectional override characters (U+202A to U+202E, U+2066 to
U+2069, U+2028, U+2029) are written as visible escapes such as `\x1b` and `\u202e` (tab is kept),
so a value from telemetry cannot hide text or drive a terminal when you read the file. Tracebacks list files and lines but no source text, and their messages get the same
treatment as above.

## `__version__`

The installed version string, e.g. `"12.1.0"`.

### Query profile

With `profile=True`, `exec_query` and `exec_query_file` return the DataFrame as usual and show a
"Query profile" summary in the cell output (written to stderr outside IPython). The summary has
these sections, in order:

- Time: wall time on the client, execution time on the service.
- CPU: total, user and kernel.
- Memory: peak per node.
- Data scanned: rows and extents scanned ("X of Y"), scanned time range, rowstore rows and size.
- Cache: memory and disk cache hits, hot and cold shard hit/miss, bypass.
- Network: inter-cluster and cross-cluster bytes.
- Tables: rows and size of each table returned.
- Result: rows and columns returned.

Values are human-readable (s, ms, B, KiB, MiB, GiB). Where a ratio applies (rows scanned out of the
total, cache hit rate) the Share column shows it as a bar. Rows the service did not report are left
out; if it reports no statistics, a "Note" row says so. Other statistics are listed under a
collapsed "All statistics (N)" section, and a footer points to `df.attrs["profile"]`.

The same statistics are on the frame as `df.attrs["profile"]`, a flat dict: `"client_elapsed_seconds"`
first, then each metric under the dotted name the service returns it by, with the service's values
(numbers, or strings such as Kusto timespans like `"00:00:00.0156"`). Which metrics appear depends on
the target (Sentinel or ADX). If the service returned no statistics it holds only
`client_elapsed_seconds`.

`profile=True` always sends the query: it skips the local result cache and, on ADX, the service's
results cache, like `cache=False`, and on Sentinel it sends `Cache-Control: no-cache` to bypass the
Log Analytics response cache (2 minutes), so the statistics come from a real run. Failing to read or show
the statistics never fails the query. The statistics are not written to `notebooks.log`.

With `exec_batch_query(..., profile=True)` every window runs fresh, like `cache=False`. The
"Query profile (N windows)" summary totals the batch: wall time of the whole call, then each metric
summed over the windows (`peak` metrics take the maximum). A "Windows" table below it has one row
per window with execution time, CPU total, peak memory, rows scanned and hot cache hit, each with a
bar. Above 200 windows only the 200 slowest by execution time are listed. In a notebook with the
`charts` extra installed, a chart of execution and CPU time per window follows the table.
`df.attrs["profile"]` is then a list with one dict per window (`window_start`, `window_end` and
that window's flat metrics), see [`exec_batch_query`](#exec_batch_query).

```python
df = exec_query("SigninLogs | take 100", profile=True)
```

To run a query several times, see [`exec_query_runs`](#exec_query_runs); to compare the profiles of several results, see [`compare_performance`](#compare_performance).

### Debug output in the cell

`exec_query`, `exec_query_file`, `exec_query_runs`, `exec_batch_query`, `format_dataframe`,
`format_dataframe_by`, `pivot_dataframe`, `merge_dataframe` and `compare_performance` take a keyword-only `debug=False`. With it, the package's
log records at DEBUG and above are also printed to that notebook cell's output for as long as the
call runs, in the same format as the file but unredacted: KQL text, workspace IDs and cluster URIs are shown in full. Debug
output is not written to the file; be careful when sharing a notebook saved with debug output:

```python
df = exec_query("SigninLogs | take 100", debug=True)
```

```
2026-10-23T14:02:11.402Z INFO security_notebook_tools.query: exec_query: started target=sentinel timeout=300 cache=True kql=hmac:1a2b3c4d5e6f len=24
2026-10-23T14:02:11.403Z DEBUG security_notebook_tools.config: SENTINEL_WORKSPACE_ID: read from the environment
2026-10-23T14:02:11.404Z INFO security_notebook_tools.query: Result cache miss; running the query on Sentinel
...
2026-10-23T14:02:12.247Z INFO security_notebook_tools.query: exec_query: finished in 0.85s tables=1 rows=10 columns=4
```

- **Scope.** The call and everything it calls are covered: nested public calls
  (`exec_batch_query` covers every window, including those run on worker threads with
  `max_workers`). A nested call with `debug=False` does not
  switch it off, and a nested `debug=True` inside a call without it covers just that inner call.
- **Only that call.** Other calls, including ones running at the same time in other threads, print
  nothing, and nothing is printed once the call has returned or raised.
- **Where it goes.** To the output stream the cell had when the call started (`sys.stdout`).
  Only the package's own records are printed, not the `azure` loggers'.
- **Never in the file.** DEBUG records are not written to `notebooks.log`; what the file gets at
  INFO and above is the same with or without `debug`. They are not passed to the root logger
  either (see [Logging](#logging)); a handler you attach to `security_notebook_tools` does get
  them.
- **Cost.** Off by default; the package logger itself is at DEBUG so the records can be created,
  but nothing is formatted or printed unless a call asked for it.
